"""``cognitrix-engine update`` / ``cognitrix update``: update a headless install.

The desktop app updates itself (Tauri's updater), and its engine with it. A
server has no such thing: it runs the engine download from the GitHub release
(unpacked into a folder such as /opt/cognitrix-engine), the desktop app's .deb
or .rpm, or the Python package (``uv tool install cognitrix``, pipx or pip).
This command works out which one it is, finds the newest version, checks what
it downloads, puts it in place and restarts the systemd service that runs it.

    cognitrix-engine update              # update now (asks first on a terminal)
    cognitrix-engine update --check      # only say whether there's a newer version
    cognitrix-engine update --to 0.7.24  # install that version (also to go back)
    cognitrix-engine update --rollback   # engine download: put the previous version back
    cognitrix-engine update --auto on    # check daily (a systemd timer) and update
    cognitrix-engine update --auto off   # stop that
    cognitrix-engine update --auto status

Who runs it: the install's owner. A root-controlled install (the engine in a
root-owned folder, a .deb/.rpm, a system pip install) is updated as root. An
install a user owns (a uv/pipx/pip install in their home, an engine folder
they own) is updated as that user and never as root, since root would run code
that user can change; the few steps that need root (systemctl, writing the
timer units) go through sudo.

Checks, for downloads from a GitHub release: the file must be the one for the
requested version and this machine; its SHA-256 must match the checksum GitHub
lists for it (its ``digest``, read over HTTPS from the API); and when this
build knows the release signing key (the desktop updater's public key, built in
by desktop/scripts/build_engine.py, or COGNITRIX_UPDATE_PUBKEY), its ``.sig``
must be a valid signature by that key, naming that file. After installing, the
installed version must be the requested one. Python package installs are
fetched by uv, pipx or pip from PyPI.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

REPO = 'theonlyamos/cognitrix'
GITHUB_API = 'https://api.github.com'
PYPI_JSON = 'https://pypi.org/pypi/cognitrix/json'
PACKAGE = 'cognitrix'
PUBKEY_FILE = 'update-pubkey.txt'
PUBKEY_ENV = 'COGNITRIX_UPDATE_PUBKEY'

# --check exits with this when a newer version exists (like `dnf check-update`).
UPDATE_AVAILABLE = 100
# The first engine with `--version` (older ones are checked with --help).
FIRST_VERSION_FLAG = '0.7.26'

UNIT_PREFIX = 'cognitrix-update'
UNIT_DIR = Path('/etc/systemd/system')
ROOT_STATE = Path('/var/lib/cognitrix-update')
DEFAULT_TIME = '04:00'

ENGINE_TOP = 'cognitrix-engine'
SYSTEM_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'


class UpdateError(Exception):
    """Something the person needs to see; nothing was changed unless it says so."""


# --------------------------------------------------------------------------
# Child processes


def host_env(extra: dict | None = None) -> dict:
    """This process's environment, minus what the frozen engine's bundle sets
    for itself (its library path would load the bundle's libraries into apt,
    rpm, systemctl or sudo)."""
    env = dict(os.environ)
    if getattr(sys, 'frozen', False):
        for key in ('LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH'):
            original = env.pop(f'{key}_ORIG', None)
            if original is not None:
                env[key] = original
            else:
                env.pop(key, None)
        for key in ('_MEIPASS2', '_PYI_APPLICATION_HOME_DIR', '_PYI_ARCHIVE_FILE', '_PYI_PARENT_PROCESS_LEVEL',
                    'TCL_LIBRARY', 'TK_LIBRARY', 'SSL_CERT_FILE'):
            env.pop(key, None)
    env.update(extra or {})
    return env


def _run_quiet(cmd: list[str], timeout: float = 30, env: dict | None = None,
               cwd: str | None = None) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env or host_env(), cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None


def is_root() -> bool:
    return hasattr(os, 'geteuid') and os.geteuid() == 0


def run_privileged(cmd: list[str], log=print, quiet: bool = False) -> bool:
    """Run a root-owned system command (systemctl, install, rm) as root: directly
    when we are root, otherwise through sudo (it asks for a password on a
    terminal; without one only a no-password rule works)."""
    if not is_root():
        sudo = shutil.which('sudo')
        if not sudo:
            log('This needs root: ' + ' '.join(cmd))
            return False
        interactive = bool(sys.stdin) and sys.stdin.isatty()
        cmd = [sudo] + ([] if interactive else ['-n']) + cmd
    try:
        if quiet:
            res = subprocess.run(cmd, env=host_env(), capture_output=True, text=True, timeout=600)
        else:
            res = subprocess.run(cmd, env=host_env(), timeout=600)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


# --------------------------------------------------------------------------
# What is installed here


@dataclass
class Install:
    # engine: the engine download (a folder); deb / rpm: the desktop app's
    # package; uv / pipx / pip: the Python package; source: a git checkout or
    # editable install; desktop: the desktop app on Windows or macOS.
    kind: str
    version: str
    root: Path | None = None  # engine: its folder; deb/rpm: the package's engine folder; Python: sys.prefix
    package: str = ''  # deb/rpm: the package name
    command: Path | None = None  # what runs this command again (the auto-update unit uses it)
    # Who controls the files: 0 for root (root and only root can change them
    # and their folders), a user's uid, or None when it's mixed.
    owner_uid: int | None = 0
    # Programs that mark a process as this install (the engine, the entry script).
    programs: list[Path] = field(default_factory=list)
    interpreter: Path | None = None  # Python installs: the environment's python
    user_site: bool = False  # pip: installed with --user
    manager: Path | None = None  # uv or pipx
    manager_env: dict = field(default_factory=dict)  # UV_TOOL_DIR, PIPX_HOME, ...
    receipt: dict = field(default_factory=dict)  # uv-receipt.toml / pipx_metadata.json

    @property
    def from_release(self) -> bool:
        return self.kind in ('engine', 'deb', 'rpm')

    @property
    def python(self) -> bool:
        return self.kind in ('uv', 'pipx', 'pip')

    @property
    def ident(self) -> str:
        """Short id for this install: its timer and state are named after it, so
        two installs on one machine don't share them."""
        key = str(self.root or self.command or self.kind)
        return hashlib.sha256(key.encode('utf-8')).hexdigest()[:8]

    @property
    def unit(self) -> str:
        return f'{UNIT_PREFIX}-{self.ident}'


def current_version() -> str:
    from cognitrix.config import VERSION
    return VERSION


def _package_owning(path: Path) -> tuple[str, str]:
    """('deb'|'rpm', package name) when the system package manager owns path."""
    if shutil.which('dpkg-query'):
        res = _run_quiet(['dpkg-query', '-S', str(path)])
        if res is not None and res.returncode == 0 and ':' in res.stdout:
            return 'deb', res.stdout.split(':', 1)[0].strip()
    if shutil.which('rpm'):
        res = _run_quiet(['rpm', '-qf', '--qf', '%{NAME}', str(path)])
        if res is not None and res.returncode == 0 and res.stdout.strip() and 'not owned' not in res.stdout:
            return 'rpm', res.stdout.strip()
    return '', ''


def _root_controlled(path: Path) -> bool:
    """Owned by root and not writable by group or others (a sticky /tmp-like
    folder doesn't count either)."""
    try:
        st = path.lstat()
    except OSError:
        return False
    return st.st_uid == 0 and not (st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def owner_of(paths: list[Path]) -> int | None:
    """Who controls these files and every folder above them: 0 when only root
    can change any of them, a user's uid when that user can (and nobody else
    but root), None when it's mixed."""
    checked: set[Path] = set()
    owners: set[int] = set()
    for path in paths:
        current = path
        while True:
            if current not in checked:
                checked.add(current)
                try:
                    st = current.lstat()
                except OSError:
                    return None
                if st.st_mode & stat.S_IWOTH and not (stat.S_ISDIR(st.st_mode) and st.st_mode & stat.S_ISVTX):
                    return None
                if st.st_uid != 0:
                    owners.add(st.st_uid)
                elif st.st_mode & stat.S_IWGRP and st.st_gid != 0:
                    return None
            if current.parent == current:
                break
            current = current.parent
    if not owners:
        return 0
    return owners.pop() if len(owners) == 1 else None


def _is_source_install() -> bool:
    import cognitrix

    pkg = Path(cognitrix.__file__).resolve().parent
    if (pkg.parent / 'pyproject.toml').is_file() and (pkg.parent / '.git').exists():
        return True
    try:
        from importlib.metadata import distribution

        text = distribution(PACKAGE).read_text('direct_url.json') or ''
    except Exception:
        return False
    try:
        info = json.loads(text) if text else {}
    except ValueError:
        return False
    return bool((info.get('dir_info') or {}).get('editable')) or 'vcs_info' in info


def _entry_points() -> tuple[list[Path], Path | None]:
    """The installed `cognitrix` scripts (from the distribution's own file
    list, so --user installs are found too) and the .dist-info folder."""
    try:
        from importlib.metadata import distribution

        dist = distribution(PACKAGE)
    except Exception:
        return [], None
    scripts: list[Path] = []
    info: Path | None = None
    for item in dist.files or []:
        located = Path(dist.locate_file(item))
        if located.name == PACKAGE and located.parent.name in ('bin', 'Scripts'):
            scripts.append(located.resolve())
        if info is None and located.parent.name.endswith('.dist-info'):
            info = located.parent.resolve()
    return scripts, info


def _read_toml(path: Path) -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        return {}
    try:
        with path.open('rb') as fh:
            return tomllib.load(fh)
    except (OSError, ValueError):
        return {}


def find_manager(name: str, home: str | None = None) -> Path | None:
    """uv or pipx: on the PATH, or where their installers put them for this user
    (~/.local/bin, ~/.cargo/bin), which a service's PATH doesn't include."""
    home = home or os.path.expanduser('~')
    extra = [os.path.join(home, '.local', 'bin'), os.path.join(home, '.cargo', 'bin')]
    path = os.pathsep.join([os.environ.get('PATH', ''), *extra])
    found = shutil.which(name, path=path)
    return Path(found) if found else None


def detect_install() -> Install:
    version = current_version()
    if getattr(sys, 'frozen', False):
        exe = Path(sys.executable).resolve()
        if not sys.platform.startswith('linux'):
            return Install('desktop', version, root=exe.parent, command=exe)
        kind, package = _package_owning(exe)
        if kind:
            return Install(kind, version, root=exe.parent, package=package, command=exe, owner_uid=0,
                           programs=[exe])
        root = exe.parent
        return Install('engine', version, root=root, command=root / ENGINE_TOP,
                       owner_uid=owner_of([root / ENGINE_TOP, root]),
                       programs=[root / ENGINE_TOP, previous_folder(root) / ENGINE_TOP])

    prefix = Path(sys.prefix).resolve()
    scripts, info = _entry_points()
    interpreter = Path(sys.executable)
    command = scripts[0] if scripts else None
    if _is_source_install():
        return Install('source', version, root=prefix, command=command, programs=scripts, interpreter=interpreter)
    owner_paths = [p for p in (info, *scripts) if p is not None] or [prefix]
    install = Install('pip', version, root=prefix, command=command, owner_uid=owner_of(owner_paths),
                      programs=scripts, interpreter=interpreter)
    home = None
    if install.owner_uid not in (None, 0):
        try:
            import pwd

            home = pwd.getpwuid(install.owner_uid).pw_dir
        except (ImportError, KeyError):
            home = None
    # uv and pipx leave a receipt in the environments they make, wherever
    # UV_TOOL_DIR or PIPX_HOME put them.
    if (prefix / 'uv-receipt.toml').is_file():
        install.kind = 'uv'
        install.receipt = _read_toml(prefix / 'uv-receipt.toml')
        install.manager = find_manager('uv', home)
        install.manager_env = {'UV_TOOL_DIR': str(prefix.parent)}
        entry = next((e for e in (install.receipt.get('tool') or {}).get('entrypoints') or []
                      if e.get('name') == PACKAGE and e.get('install-path')), None)
        if entry:
            install.manager_env['UV_TOOL_BIN_DIR'] = str(Path(entry['install-path']).parent)
            install.command = Path(entry['install-path'])
    elif (prefix / 'pipx_metadata.json').is_file():
        install.kind = 'pipx'
        try:
            install.receipt = json.loads((prefix / 'pipx_metadata.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            install.receipt = {}
        install.manager = find_manager('pipx', home)
        install.manager_env = {'PIPX_HOME': str(prefix.parent.parent)}
    else:
        import site

        user_site = getattr(site, 'USER_SITE', None)
        install.user_site = bool(user_site and info and info.is_relative_to(Path(user_site).resolve()))
    return install


# --------------------------------------------------------------------------
# Versions


def _version_key(text: str):
    text = text.strip().lstrip('vV')
    try:
        from packaging.version import Version

        return (0, Version(text))
    except Exception:
        parts = []
        for piece in re.split(r'[.+-]', text):
            parts.append(int(piece) if piece.isdigit() else -1)
        return (1, tuple(parts))


def is_newer(candidate: str, current: str) -> bool:
    a, b = _version_key(candidate), _version_key(current)
    if a[0] != b[0]:
        return candidate.strip().lstrip('vV') != current.strip().lstrip('vV')
    return a[1] > b[1]


def same_version(a: str, b: str) -> bool:
    a, b = a.strip().lstrip('vV'), b.strip().lstrip('vV')
    return a == b or (not is_newer(a, b) and not is_newer(b, a))


def machine_arch() -> str:
    machine = platform.machine().lower()
    if machine in ('x86_64', 'amd64'):
        return 'x86_64'
    if machine in ('aarch64', 'arm64'):
        return 'aarch64'
    raise UpdateError(f'There are no Linux downloads for this processor ({machine}).')


def asset_name_pattern(kind: str, arch: str, version: str) -> re.Pattern:
    """The download for this install, this machine and exactly this version."""
    ver = re.escape(version.lstrip('vV'))
    if kind == 'engine':
        return re.compile(rf'^cognitrix-engine-{ver}-linux-{arch}\.tar\.gz$')
    if kind == 'deb':
        deb_arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}[arch]
        return re.compile(rf'^Cognitrix_{ver}_{deb_arch}\.deb$')
    if kind == 'rpm':
        return re.compile(rf'^Cognitrix-{ver}-\d+\.{arch}\.rpm$')
    raise UpdateError(f'No release download for a {kind} install.')


# --------------------------------------------------------------------------
# Network


def _request(url: str, accept: str = 'application/json') -> urllib.request.Request:
    headers = {'Accept': accept, 'User-Agent': 'cognitrix-updater'}
    if url.startswith(GITHUB_API):
        headers['X-GitHub-Api-Version'] = '2022-11-28'
    return urllib.request.Request(url, headers=headers)


def get_json(url: str, timeout: float = 30) -> dict:
    try:
        with urllib.request.urlopen(_request(url), timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(f'Not found: {url}') from exc
        raise UpdateError(f'{url} answered {exc.code} {exc.reason}.') from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise UpdateError(f'Could not reach {url}: {exc}') from exc


def release_info(version: str = '') -> dict:
    """The newest published GitHub release, or the one for `version`."""
    if version:
        url = f'{GITHUB_API}/repos/{REPO}/releases/tags/v{version.lstrip("vV")}'
    else:
        url = f'{GITHUB_API}/repos/{REPO}/releases/latest'
    return get_json(url)


def pypi_version(version: str = '') -> str:
    data = get_json(PYPI_JSON)
    if version:
        version = version.lstrip('vV')
        if version not in (data.get('releases') or {}):
            raise UpdateError(f'Version {version} is not on PyPI.')
        return version
    return str((data.get('info') or {}).get('version') or '')


def download(url: str, dest: Path, timeout: float = 60) -> str:
    """Save url to dest; returns the file's SHA-256 (hex)."""
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(_request(url, 'application/octet-stream'), timeout=timeout) as resp, \
                open(dest, 'wb') as out:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
    except (urllib.error.URLError, OSError) as exc:
        raise UpdateError(f'Download failed ({url}): {exc}') from exc
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Signatures (minisign, the format Tauri's updater signs with)


def _minisign_lines(text: str) -> list[str]:
    """Tauri stores minisign files base64-encoded as a whole; plain ones work too."""
    text = text.strip()
    if not text.startswith('untrusted comment:'):
        try:
            text = base64.b64decode(text, validate=False).decode('utf-8')
        except (ValueError, UnicodeDecodeError) as exc:
            raise UpdateError('The signature or key is not in minisign format.') from exc
    return [line for line in text.splitlines() if line.strip()]


def parse_public_key(text: str) -> tuple[bytes, bytes]:
    """(key id, 32-byte Ed25519 key) from a minisign public key."""
    lines = _minisign_lines(text)
    line = lines[1] if lines[0].startswith('untrusted comment:') else lines[0]
    raw = base64.b64decode(line)
    if len(raw) != 42 or raw[:2] != b'Ed':
        raise UpdateError('The update public key is not a minisign Ed25519 key.')
    return raw[2:10], raw[10:]


def verify_signature(path: Path, sig_text: str, pubkey_text: str, expected_name: str = '') -> None:
    """Raise UpdateError unless sig_text is a valid minisign signature of path
    by the key and, with expected_name, its signed comment names that file."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key_id, key = parse_public_key(pubkey_text)
    lines = _minisign_lines(sig_text)
    if len(lines) < 4 or not lines[2].startswith('trusted comment: '):
        raise UpdateError(f'The signature for {path.name} is malformed.')
    raw = base64.b64decode(lines[1])
    if len(raw) != 74:
        raise UpdateError(f'The signature for {path.name} is malformed.')
    algorithm, sig_key_id, signature = raw[:2], raw[2:10], raw[10:]
    if sig_key_id != key_id:
        raise UpdateError(f'{path.name} is signed with a different key than this install trusts.')
    if algorithm == b'ED':
        hasher = hashlib.blake2b(digest_size=64)
        with open(path, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b''):
                hasher.update(chunk)
        message = hasher.digest()
    elif algorithm == b'Ed':
        message = path.read_bytes()
    else:
        raise UpdateError(f'The signature for {path.name} uses an unknown algorithm.')
    trusted = lines[2][len('trusted comment: '):]
    public = Ed25519PublicKey.from_public_bytes(key)
    try:
        public.verify(signature, message)
        public.verify(base64.b64decode(lines[3]), signature + trusted.encode('utf-8'))
    except (InvalidSignature, ValueError) as exc:
        raise UpdateError(f'The signature for {path.name} is not valid. Nothing was installed.') from exc
    # Tauri names the file it signed in the trusted comment; a valid signature
    # for a different download (an older version, another architecture) or one
    # that names no file is no good.
    if expected_name:
        match = re.search(r'(?:^|\s)file:(\S+)', trusted)
        if not match:
            raise UpdateError(f'The signature for {expected_name} does not name the file it signed.')
        if match.group(1) != expected_name:
            raise UpdateError(f'The signature is for {match.group(1)}, not {expected_name}.')


def trusted_public_key() -> str:
    value = os.environ.get(PUBKEY_ENV, '').strip()
    if value:
        return value
    base = getattr(sys, '_MEIPASS', None)
    if base:
        path = Path(base) / PUBKEY_FILE
        if path.is_file():
            return path.read_text(encoding='utf-8').strip()
    return ''


def release_asset(release: dict, kind: str, arch: str, version: str) -> tuple[dict, dict | None]:
    """(the download, its .sig) for this machine and version, ready to install:
    one match, a published checksum, and a signature when this install checks them."""
    pattern = asset_name_pattern(kind, arch, version)
    assets = release.get('assets') or []
    matches = [a for a in assets if pattern.match(a.get('name', ''))]
    if not matches:
        raise UpdateError(f'Release {release.get("tag_name")} has no {kind} download for this machine ({arch}) '
                          'yet. Its builds may still be running; try again later.')
    if len(matches) > 1:
        raise UpdateError(f'Release {release.get("tag_name")} has more than one {kind} download for {arch}: '
                          + ', '.join(a['name'] for a in matches))
    asset = matches[0]
    if not str(asset.get('digest') or '').startswith('sha256:'):
        raise UpdateError(f'GitHub lists no checksum for {asset["name"]}, so it can not be installed.')
    sig = None
    if trusted_public_key():
        sig = next((a for a in assets if a.get('name') == asset['name'] + '.sig'), None)
        if sig is None:
            raise UpdateError(f'{asset["name"]} has no signature in the release, and this install checks '
                              'signatures (releases before signing was set up have none). Nothing was installed.')
    return asset, sig


def fetch_verified(release: dict, kind: str, arch: str, version: str, folder: Path, log=print) -> Path:
    """Download this install's file for `version` from the release into folder and check it."""
    asset, sig_asset = release_asset(release, kind, arch, version)
    name = asset['name']
    digest = str(asset['digest'])
    dest = folder / name
    log(f'Downloading {name} ({int(asset.get("size") or 0) / 1e6:.0f} MB)...')
    got = download(asset['browser_download_url'], dest)
    if got != digest.split(':', 1)[1].lower():
        dest.unlink(missing_ok=True)
        raise UpdateError(f'{name} does not match its published SHA-256 checksum. Nothing was installed.')
    if sig_asset is not None:
        sig_path = folder / sig_asset['name']
        download(sig_asset['browser_download_url'], sig_path)
        verify_signature(dest, sig_path.read_text(encoding='utf-8'), trusted_public_key(), expected_name=name)
        log('Checked the SHA-256 checksum and the release signature.')
    else:
        log('Checked the SHA-256 checksum (this build has no signing key to check a signature with).')
    return dest


# --------------------------------------------------------------------------
# Folder swaps that never leave the engine's path empty


RENAME_EXCHANGE = 2
_SYS_RENAMEAT2 = {'x86_64': 316, 'aarch64': 276}


def exchange(a: Path, b: Path) -> bool:
    """Swap two paths in one step (Linux renameat2 RENAME_EXCHANGE). False
    when the system or file system can't, and nothing was changed."""
    if not sys.platform.startswith('linux'):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return False
    args = (-100, os.fsencode(str(a)), -100, os.fsencode(str(b)), RENAME_EXCHANGE)  # AT_FDCWD
    func = getattr(libc, 'renameat2', None)
    if func is not None:
        func.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = func(*args)
    else:
        number = _SYS_RENAMEAT2.get(platform.machine().lower())
        if number is None:
            return False
        result = libc.syscall(number, *args)
    if result == 0:
        return True
    err = ctypes.get_errno()
    if err in (22, 38, 95):  # EINVAL, ENOSYS, EOPNOTSUPP: not supported here
        return False
    raise OSError(err, os.strerror(err), str(a))


def previous_folder(root: Path) -> Path:
    return root.with_name(root.name + '.previous')


def pending_folder(root: Path) -> Path:
    return root.with_name(root.name + '.pending')


def _swap_folder(root: Path) -> Path:
    return root.with_name(root.name + '.swap')


def recover_interrupted(root: Path, log=print) -> None:
    """A switch done by renames (no atomic exchange) leaves <root>.swap while
    it runs. Finish or undo one that was cut off."""
    swap = _swap_folder(root)
    if not swap.exists():
        return
    if not root.exists():
        os.rename(swap, root)
        log(f'An earlier switch was cut off; put {root} back from {swap.name}.')
        return
    raise UpdateError(f'An earlier switch was cut off and left {swap} next to {root}. Check which one is '
                      'complete, remove the other, then run this again.')


def replace_folder(new: Path, root: Path, keep_as: Path) -> None:
    """Put `new` at `root`, and what was at root at `keep_as` (which must not exist).
    root always holds a complete engine, even when this is cut off."""
    if exchange(new, root):
        os.rename(new, keep_as)  # `new` now holds the old engine
        return
    swap = _swap_folder(root)
    os.rename(root, swap)
    try:
        os.rename(new, root)
    except OSError:
        os.rename(swap, root)
        raise
    os.rename(swap, keep_as)


# --------------------------------------------------------------------------
# Putting it in place


def _safe_members(tar: tarfile.TarFile) -> None:
    for member in tar.getmembers():
        name = member.name
        if name.startswith('/') or '..' in Path(name).parts:
            raise UpdateError(f'The download holds an unsafe path ({name}).')
        if Path(name).parts[0] != ENGINE_TOP:
            raise UpdateError(f'The download is not an engine folder ({name}).')
        if not (member.isfile() or member.isdir() or member.issym()):
            raise UpdateError(f'The download holds an unexpected entry ({name}).')


def _readable_tree(path: Path) -> None:
    """Folders 0755, files readable by all (and runnable by all when the owner
    can run them), whatever umask the updater ran with: the service's own
    account has to load every file."""
    for dirpath, _dirnames, filenames in os.walk(path):
        os.chmod(dirpath, 0o755)
        for name in filenames:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            mode = os.stat(full).st_mode & 0o777
            mode = (mode | 0o444) & ~0o022
            if mode & 0o100:
                mode |= 0o111
            os.chmod(full, mode)


def engine_version(exe: Path) -> str:
    """What `cognitrix-engine --version` prints ('' when it can't say)."""
    res = _run_quiet([str(exe), '--version'], timeout=180)
    if res is None or res.returncode != 0:
        return ''
    return res.stdout.strip().splitlines()[-1].strip() if res.stdout.strip() else ''


def check_engine_starts(exe: Path, expected: str) -> None:
    """The unpacked engine must start and be exactly the expected version.
    Engines before --version existed are only checked with --help."""
    found = engine_version(exe)
    if found:
        if not same_version(found, expected):
            raise UpdateError(f'The download says it is {found}, not {expected}. Nothing was changed.')
        return
    if is_newer(FIRST_VERSION_FLAG, expected):
        helped = _run_quiet([str(exe), '--help'], timeout=180)
        if helped is not None and helped.returncode == 0:
            return
    raise UpdateError('The new engine did not start. Nothing was changed.')


def stage_engine(archive: Path, root: Path, expected: str) -> Path:
    """Unpack and check the engine into <root>.pending; returns that folder."""
    parent = root.parent
    if not os.access(parent, os.W_OK) or not os.access(root, os.W_OK):
        raise UpdateError(f'No permission to replace {root}. Run this as the account that owns it.')
    pending = pending_folder(root)
    if pending.exists():
        shutil.rmtree(pending)
    staging = Path(tempfile.mkdtemp(prefix=f'.{root.name}-new-', dir=parent))
    old_umask = os.umask(0o022)
    try:
        with tarfile.open(archive, 'r:gz') as tar:
            _safe_members(tar)
            if hasattr(tarfile, 'data_filter'):
                tar.extractall(staging, filter='data')
            else:  # Python < 3.12; the members were checked above
                tar.extractall(staging)  # noqa: S202
        new = staging / ENGINE_TOP
        if not (new / ENGINE_TOP).is_file():
            raise UpdateError('The download has no cognitrix-engine program in it.')
        _readable_tree(new)
        check_engine_starts(new / ENGINE_TOP, expected)
        os.chmod(new, root.stat().st_mode & 0o7777 | 0o555)
        os.rename(new, pending)
        return pending
    finally:
        os.umask(old_umask)
        shutil.rmtree(staging, ignore_errors=True)


def activate_engine(root: Path, log=print) -> None:
    """Switch to the staged engine in <root>.pending; the old one is kept as
    <root>.previous for --rollback. The running engine keeps its open files
    until it is restarted."""
    pending = pending_folder(root)
    previous = previous_folder(root)
    recover_interrupted(root, log)
    if previous.exists():
        shutil.rmtree(previous)
    replace_folder(pending, root, previous)


def install_engine(archive: Path, root: Path, expected: str, log=print) -> None:
    stage_engine(archive, root, expected)
    activate_engine(root, log)
    log(f'Installed {expected} in {root} (the old version is kept in {previous_folder(root)}).')


def rollback_engine(root: Path, log=print) -> None:
    recover_interrupted(root, log)
    previous = previous_folder(root)
    if not (previous / ENGINE_TOP).is_file():
        raise UpdateError(f'There is no previous version to go back to ({previous}).')
    if not os.access(root.parent, os.W_OK):
        raise UpdateError(f'No permission to change {root.parent}. Run this as the account that owns it.')
    if not exchange(previous, root):
        swap = _swap_folder(root)
        os.rename(root, swap)
        try:
            os.rename(previous, root)
        except OSError:
            os.rename(swap, root)
            raise
        os.rename(swap, previous)
    log(f'Put the previous version back in {root}; the newer one is now in {previous}.')


def installed_package_version(kind: str, package: str) -> str:
    if kind == 'deb':
        res = _run_quiet(['dpkg-query', '-W', '-f=${Version}', package])
    else:
        res = _run_quiet(['rpm', '-q', '--qf', '%{VERSION}', package])
    if res is None or res.returncode != 0:
        return ''
    return res.stdout.strip().split('-', 1)[0]


def package_command(path: Path, kind: str, downgrade: bool) -> tuple[list[str], dict]:
    if kind == 'deb':
        tool = shutil.which('apt-get')
        cmd = [tool, 'install', '-y', '--allow-downgrades', str(path)] if tool else ['dpkg', '-i', str(path)]
        return cmd, host_env({'DEBIAN_FRONTEND': 'noninteractive'})
    dnf, yum, zypper = shutil.which('dnf'), shutil.which('yum'), shutil.which('zypper')
    if dnf or yum:
        tool = dnf or yum
        # A local `install` of an older package is a no-op there; `downgrade` isn't.
        return [tool, 'downgrade' if downgrade else 'install', '-y', str(path)], host_env()
    if zypper:
        return [zypper, '--non-interactive', 'install', '--allow-unsigned-rpm', '--oldpackage', str(path)], host_env()
    return ['rpm', '-U', '--oldpackage', str(path)], host_env()


def install_package(path: Path, install: Install, target: str, log=print) -> None:
    if not is_root():
        raise UpdateError('Installing the package needs root. Run this with sudo.')
    downgrade = is_newer(install.version, target)
    cmd, env = package_command(path, install.kind, downgrade)
    log('+ ' + ' '.join(cmd))
    res = subprocess.run(cmd, env=env)
    if res.returncode != 0:
        raise UpdateError(f'{Path(cmd[0]).name} failed (exit {res.returncode}).')
    found = installed_package_version(install.kind, install.package)
    if not same_version(found, target):
        raise UpdateError(f'{Path(cmd[0]).name} finished, but {install.package} is {found or "unknown"}, '
                          f'not {target}.')


def _requirement_extras(text: str) -> str:
    match = re.match(r'^\s*cognitrix\s*(\[[^\]]*\])', text or '')
    return match.group(1) if match else ''


def python_upgrade_commands(install: Install, target: str, pinned: bool) -> list[list[str]]:
    """The command(s) that install `target` (exactly, with pinned; at least, without)."""
    if install.kind == 'uv':
        if install.manager is None:
            raise UpdateError("This is a uv tool install, but uv can't be found (PATH, ~/.local/bin, ~/.cargo/bin).")
        tool = install.receipt.get('tool') or {}
        main, extra_reqs = '', []
        for req in tool.get('requirements') or []:
            name = str(req.get('name') or '')
            spec = (f'{name}[{",".join(req["extras"])}]' if req.get('extras') else name) + str(req.get('specifier') or '')
            if name == PACKAGE:
                main = f'{name}[{",".join(req["extras"])}]' if req.get('extras') else name
            else:
                extra_reqs.append(spec)
        main = (main or PACKAGE) + (f'=={target}' if pinned else f'>={target}')
        # `uv tool install --force` with a new requirement replaces a pin an
        # earlier --to left, so later updates aren't stuck on it.
        cmd = [str(install.manager), 'tool', 'install', '--force', main]
        for req in extra_reqs:
            cmd += ['--with', req]
        python = tool.get('python')
        if isinstance(python, str) and python:
            cmd += ['--python', python]
        else:
            cmd += ['--python', f'{sys.version_info.major}.{sys.version_info.minor}']
        return [cmd]
    if install.kind == 'pipx':
        if install.manager is None:
            raise UpdateError("This is a pipx install, but pipx can't be found (PATH, ~/.local/bin).")
        main = install.receipt.get('main_package') or {}
        spec = str(main.get('package_or_url') or PACKAGE)
        extras = _requirement_extras(spec)
        cmds = [[str(install.manager), 'install', '--force',
                 f'{PACKAGE}{extras}' + (f'=={target}' if pinned else f'>={target}')]]
        injected = sorted((install.receipt.get('injected_packages') or {}).keys())
        for name in injected:
            pkg = install.receipt['injected_packages'][name]
            cmds.append([str(install.manager), 'inject', PACKAGE, str(pkg.get('package_or_url') or name)])
        return cmds
    spec = f'{PACKAGE}=={target}' if pinned else f'{PACKAGE}>={target}'
    cmd = [str(install.interpreter or sys.executable), '-m', 'pip', 'install', '--upgrade', spec]
    if install.user_site:
        cmd.append('--user')
    return [cmd]


def upgrade_python(install: Install, target: str, pinned: bool, log=print) -> str:
    env = host_env(install.manager_env)
    for cmd in python_upgrade_commands(install, target, pinned):
        log('+ ' + ' '.join(cmd))
        res = subprocess.run(cmd, env=env)
        if res.returncode != 0:
            raise UpdateError(f'{Path(cmd[0]).name} failed (exit {res.returncode}).')
    interpreter = install.interpreter or Path(sys.executable)
    probe = _run_quiet([str(interpreter), '-c', 'import importlib.metadata as m; print(m.version("cognitrix"))'],
                       env=env, cwd='/')
    return probe.stdout.strip() if probe is not None and probe.returncode == 0 else ''


# --------------------------------------------------------------------------
# The systemd service that runs it


@dataclass(frozen=True)
class Service:
    name: str
    user: bool = False  # in the user's own systemd manager (`systemctl --user`)

    @property
    def arg(self) -> str:
        return ('user:' if self.user else '') + self.name

    @classmethod
    def parse(cls, text: str) -> Service:
        if text.startswith('user:'):
            return cls(text[5:], True)
        return cls(text)

    def systemctl(self) -> list[str]:
        return ['systemctl'] + (['--user'] if self.user else [])


def systemd_running() -> bool:
    return bool(shutil.which('systemctl')) and Path('/run/systemd/system').is_dir()


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f'/proc/{pid}/cmdline').read_bytes()
    except OSError:
        return []
    return [a.decode('utf-8', 'replace') for a in raw.split(b'\0') if a]


def _real(path: str | Path) -> Path | None:
    text = str(path)
    if text.endswith(' (deleted)'):
        text = text[:-len(' (deleted)')]
    if not text.startswith('/'):
        return None
    try:
        return Path(text).resolve()
    except OSError:
        return None


def process_is_install(pid: int, install: Install) -> bool:
    """Whether the process runs this install: the engine program itself, the
    install's `cognitrix` script, or its interpreter with `-m cognitrix`.
    Sharing a folder (like /usr) with it isn't enough."""
    programs = {p for p in (_real(x) for x in install.programs) if p is not None}
    try:
        exe = _real(os.readlink(f'/proc/{pid}/exe'))
    except OSError:
        exe = None
    argv = _cmdline(pid)
    if install.from_release:
        return exe in programs or any(_real(a) in programs for a in argv[:1])
    # A Python script: argv is [interpreter, script, ...].
    if any(_real(a) in programs for a in argv[:2]):
        return True
    if install.interpreter is not None and '-m' in argv[:4]:
        module = argv[argv.index('-m') + 1] if argv.index('-m') + 1 < len(argv) else ''
        if module == PACKAGE or module.startswith(PACKAGE + '.'):
            interp = Path(argv[0]) if argv and argv[0].startswith('/') else None
            mine = Path(install.interpreter)
            return interp is not None and (interp == mine or _real(interp) == _real(mine)) and \
                (interp == mine or interp.parent == mine.parent)
    return False


def parse_show(text: str) -> list[dict]:
    units, current = [], {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                units.append(current)
                current = {}
            continue
        key, _, value = line.partition('=')
        current[key] = value
    if current:
        units.append(current)
    return units


def _manager_services(install: Install, user: bool) -> list[Service]:
    base = ['systemctl'] + (['--user'] if user else [])
    listed = _run_quiet(base + ['list-units', '--type=service', '--state=running', '--no-legend', '--plain'])
    if listed is None or listed.returncode != 0:
        return []
    names = [line.split()[0] for line in listed.stdout.splitlines() if line.strip()]
    names = [n for n in names if not n.startswith(UNIT_PREFIX)]
    if not names:
        return []
    shown = _run_quiet(base + ['show', '-p', 'Id', '-p', 'MainPID'] + names)
    if shown is None or shown.returncode != 0:
        return []
    found = []
    for unit in parse_show(shown.stdout):
        pid = int(unit.get('MainPID') or 0)
        if pid <= 0 or pid == os.getpid() or not unit.get('Id'):
            continue
        if process_is_install(pid, install):
            found.append(Service(unit['Id'], user))
    return found


def find_services(install: Install) -> list[Service]:
    """Running systemd services (system-wide, and this user's own when not root)
    whose main process is this install."""
    if not systemd_running() or not install.programs:
        return []
    found = _manager_services(install, user=False)
    if not is_root():
        found += _manager_services(install, user=True)
    return found


def named_services(names: list[str]) -> list[Service]:
    """--service NAME (or user:NAME): a name with no prefix is this user's own
    service when only their manager knows it, else a system one."""
    services = []
    for text in names:
        service = Service.parse(text)
        if not service.user and not is_root() and systemd_running():
            system = _run_quiet(['systemctl', 'cat', service.name])
            if system is None or system.returncode != 0:
                mine = _run_quiet(['systemctl', '--user', 'cat', service.name])
                if mine is not None and mine.returncode == 0:
                    service = Service(service.name, True)
        services.append(service)
    return services


def restart_services(services: list[Service], log=print) -> bool:
    ok = True
    for service in services:
        cmd = service.systemctl() + ['--no-ask-password', 'restart', service.name]
        if service.user:
            res = _run_quiet(cmd, timeout=180)
            done = res is not None and res.returncode == 0
        else:
            done = run_privileged(cmd, log)
        if done:
            log(f'Restarted {service.name}.')
        else:
            ok = False
            how = 'systemctl --user' if service.user else 'sudo systemctl'
            log(f'Could not restart {service.name}. It still runs the old version: run {how} restart '
                f'{service.name}, or run this command again.')
    return ok


# --------------------------------------------------------------------------
# State kept between runs: a lock, and restarts still owed


def state_dir(install: Install) -> Path:
    if install.owner_uid == 0:
        return ROOT_STATE / install.ident
    base = os.environ.get('XDG_STATE_HOME') or os.path.join(os.path.expanduser('~'), '.local', 'state')
    return Path(base) / 'cognitrix-update' / install.ident


class install_lock:
    """One update or rollback at a time per install (a timer and a person at
    once). The lock file stays; only the lock on it comes and goes."""

    def __init__(self, install: Install):
        self.path = state_dir(install) / 'lock'
        self.fh = None

    def __enter__(self):
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        self.fh = open(self.path, 'a')
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.fh.close()
            raise UpdateError('Another update of this install is running.') from exc
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            self.fh.close()  # releases the lock; the file stays for the next run
        return False


def _owed_file(install: Install) -> Path:
    return state_dir(install) / 'restart-owed'


def owe_restart(install: Install, services: list[Service]) -> None:
    path = _owed_file(install)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(s.arg for s in services) + '\n', encoding='utf-8')


def restarts_owed(install: Install) -> list[Service]:
    try:
        text = _owed_file(install).read_text(encoding='utf-8')
    except OSError:
        return []
    return [Service.parse(line.strip()) for line in text.splitlines() if line.strip()]


def settle_restarts(install: Install, services: list[Service], log=print) -> bool:
    """Restart services after an install; remember the ones that didn't, so
    the next run tries again even when there's nothing new to install."""
    if not services:
        return True
    if restart_services(services, log):
        _owed_file(install).unlink(missing_ok=True)
        return True
    owe_restart(install, services)
    return False


# --------------------------------------------------------------------------
# Opt-in auto-update (a systemd timer)


def _valid_time(text: str) -> str:
    if not re.fullmatch(r'([01]?\d|2[0-3]):[0-5]\d', text or ''):
        raise UpdateError(f'--at takes a time like 04:00, not {text!r}.')
    hour, minute = text.split(':')
    return f'{int(hour):02d}:{minute}'


def _systemd_quote(arg: str) -> str:
    if re.fullmatch(r'[A-Za-z0-9_@%+=:,./-]+', arg):
        return arg
    return '"' + arg.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _env_line(key: str, value: str) -> str:
    return 'Environment=' + _systemd_quote(f'{key}={value}')


def unit_files(install: Install, services: list[Service], at: str, pubkey: str = '',
               no_restart: bool = False) -> dict[str, str]:
    """The systemd units that run `update --yes` once a day for this install.

    Root-controlled installs update as root. An install a user owns updates as
    that user (root never runs code that user can change). Services in that
    user's own manager are restarted by the update itself; system services by
    a separate root unit that watches the stamp the update leaves behind."""
    if install.command is None:
        raise UpdateError("Can't tell which program to run for updates here.")
    unit = install.unit
    args = [str(install.command), 'update', '--yes']
    service_lines = [
        '[Unit]',
        f'Description=Update Cognitrix ({install.root})',
        'Wants=network-online.target',
        'After=network-online.target',
        '',
        '[Service]',
        'Type=oneshot',
    ]
    if pubkey:
        # The signing key this install was set up to check, so the timer checks it too.
        service_lines.append(_env_line(PUBKEY_ENV, pubkey))
    files: dict[str, str] = {}
    system_services = [s for s in services if not s.user]
    user_services = [s for s in services if s.user]
    if no_restart:
        services, system_services, user_services = [], [], []
        args.append('--no-restart')
    if install.owner_uid == 0:
        # With no services named, each run looks for the running ones itself.
        args += [a for s in services for a in ('--service', s.arg)]
    elif install.owner_uid is not None:
        import pwd

        entry = pwd.getpwuid(install.owner_uid)
        stamp = Path('/var/lib') / unit / 'updated'
        args += [a for s in user_services for a in ('--service', s.arg)]
        args += ['--stamp', str(stamp)]
        path_dirs = [str(install.manager.parent)] if install.manager else []
        path_dirs += [os.path.join(entry.pw_dir, '.local', 'bin'), SYSTEM_PATH]
        service_lines += [f'User={entry.pw_name}', f'StateDirectory={unit}',
                          _env_line('PATH', ':'.join(path_dirs)),
                          _env_line('XDG_RUNTIME_DIR', f'/run/user/{install.owner_uid}')]
        for key, value in sorted(install.manager_env.items()):
            service_lines.append(_env_line(key, value))
        if system_services:
            files[f'{unit}-restart.path'] = '\n'.join([
                '[Unit]',
                f'Description=Restart Cognitrix after an update ({install.root})',
                '',
                '[Path]',
                f'PathChanged={stamp}',
                f'Unit={unit}-restart.service',
                '',
                '[Install]',
                'WantedBy=multi-user.target',
                '',
            ])
            files[f'{unit}-restart.service'] = '\n'.join([
                '[Unit]',
                f'Description=Restart Cognitrix after an update ({install.root})',
                '',
                '[Service]',
                'Type=oneshot',
                'ExecStart=/usr/bin/env systemctl restart ' + ' '.join(s.name for s in system_services),
                '',
            ])
    else:
        raise UpdateError(_mixed_owner_message(install))
    service_lines += ['ExecStart=' + ' '.join(_systemd_quote(a) for a in args), '']
    files[f'{unit}.service'] = '\n'.join(service_lines)
    files[f'{unit}.timer'] = '\n'.join([
        '[Unit]',
        f'Description=Check for Cognitrix updates daily ({install.root})',
        '',
        '[Timer]',
        f'OnCalendar=*-*-* {at}:00',
        'RandomizedDelaySec=30m',
        'Persistent=true',
        '',
        '[Install]',
        'WantedBy=timers.target',
        '',
    ])
    return files


def _need_systemd() -> None:
    if not systemd_running():
        raise UpdateError('Auto-update uses a systemd timer, and systemd is not running here.')


def _unit_names(install: Install) -> list[str]:
    u = install.unit
    return [f'{u}.timer', f'{u}-restart.path', f'{u}.service', f'{u}-restart.service']


def auto_on(install: Install, services: list[Service], at: str, log=print, no_restart: bool = False) -> None:
    _need_systemd()
    files = unit_files(install, services, at, os.environ.get(PUBKEY_ENV, '').strip(), no_restart)
    stale = [n for n in _unit_names(install) if n not in files and (UNIT_DIR / n).exists()]
    with tempfile.TemporaryDirectory(prefix='cognitrix-units-') as tmp:
        for name, text in files.items():
            (Path(tmp) / name).write_text(text, encoding='utf-8')
        ok = run_privileged(['install', '-m', '0644', '-o', 'root', '-g', 'root',
                             *[str(Path(tmp) / n) for n in files], str(UNIT_DIR)], log)
    if not ok:
        raise UpdateError(f'Could not write the timer to {UNIT_DIR} (this step needs root).')
    for name in stale:
        run_privileged(['systemctl', 'disable', '--now', name], log, quiet=True)
        run_privileged(['rm', '-f', str(UNIT_DIR / name)], log)
    run_privileged(['systemctl', 'daemon-reload'], log)
    to_enable = [n for n in files if n.endswith(('.timer', '.path'))]
    if not run_privileged(['systemctl', 'enable', '--now', *to_enable], log):
        raise UpdateError('systemctl could not turn the timer on.')
    log(f'Auto-update is on for {install.root}: every day around {at} (within 30 minutes), it checks for a '
        f'new version and installs it. Timer: {install.unit}.timer')
    if no_restart:
        log('Nothing is restarted after an update (--no-restart).'
            + (' The engine download is then only staged; it takes over at the next update you run yourself.'
               if install.kind == 'engine' else ' The service keeps the old code until it restarts.'))
    elif services:
        log('After an update it restarts: ' + ', '.join(s.name for s in services) + '.')
    elif install.owner_uid == 0:
        log('No running Cognitrix service was found now; each update restarts the ones running then.')
    else:
        log('No running Cognitrix service was found, so nothing is restarted after an update. '
            'Pass --service NAME to name one.')


def _unit_active(name: str) -> str:
    res = _run_quiet(['systemctl', 'is-active', name])
    return res.stdout.strip() if res is not None else 'unknown'


def auto_off(install: Install, log=print, wait_s: float = 3600) -> None:
    _need_systemd()
    names = _unit_names(install)
    found = [n for n in names if (UNIT_DIR / n).exists()]
    if not found:
        log('Auto-update was not on for this install.')
        return
    # Stop what starts updates first, then let a running update finish: stopping
    # it mid-way could cut off a package install or a folder switch.
    for name in names[:2]:
        if name in found:
            run_privileged(['systemctl', 'disable', '--now', name], log, quiet=True)
    deadline = time.time() + wait_s
    for name in names[2:]:
        if name in found and _unit_active(name) in ('activating', 'active', 'reloading'):
            log(f'An update is running ({name}); waiting for it to finish...')
            while _unit_active(name) in ('activating', 'active', 'reloading') and time.time() < deadline:
                time.sleep(5)
    if not run_privileged(['rm', '-f', *[str(UNIT_DIR / n) for n in found]], log):
        raise UpdateError(f'Could not remove the timer from {UNIT_DIR} (this step needs root).')
    run_privileged(['systemctl', 'daemon-reload'], log)
    log('Auto-update is off.')


def auto_status(install: Install, log=print) -> int:
    timer = f'{install.unit}.timer'
    if not (UNIT_DIR / timer).exists():
        log(f'Auto-update is off for {install.root}. Turn it on with: {_prog(install)} update --auto on')
        return 0
    shown = _run_quiet(['systemctl', 'show', '-p', 'ActiveState', '-p', 'UnitFileState',
                        '-p', 'NextElapseUSecRealtime', '-p', 'LastTriggerUSec', timer])
    info = parse_show(shown.stdout)[0] if shown is not None and shown.returncode == 0 and shown.stdout.strip() else {}
    active, enabled = info.get('ActiveState', 'unknown'), info.get('UnitFileState', 'unknown')
    if active == 'active':
        log(f'Auto-update is on ({timer}).')
    elif active == 'failed':
        log(f'Auto-update is set up, but its timer failed ({timer}). See: systemctl status {timer}')
    else:
        log(f'Auto-update is set up but not running (timer {active}, {enabled}). '
            f'Start it with: sudo systemctl enable --now {timer}')
    if active == 'active' and info.get('NextElapseUSecRealtime'):
        log(f'Next check: {info["NextElapseUSecRealtime"]}')
    if info.get('LastTriggerUSec') and info['LastTriggerUSec'] != 'n/a':
        log(f'Last check: {info["LastTriggerUSec"]}')
    last = _run_quiet(['systemctl', 'show', '-p', 'Result', f'{install.unit}.service'])
    if last is not None and last.returncode == 0 and 'Result=' in last.stdout:
        result = last.stdout.strip().split('=', 1)[1]
        log(f'Last result: {result} (details: journalctl -u {install.unit})')
    return 0


# --------------------------------------------------------------------------
# The command


def add_parser(subparsers, engine: bool = False) -> None:
    prog_hint = 'cognitrix-engine' if engine else 'cognitrix'
    p = subparsers.add_parser(
        'update', help='Update this install to the newest version (servers; the desktop app updates itself)',
        description=f'Update this install of Cognitrix and restart its service. '
                    f'`{prog_hint} update --auto on` checks every day instead.')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='Only say whether a newer version exists '
                      f'(exit code {UPDATE_AVAILABLE} when one does)')
    mode.add_argument('--rollback', action='store_true',
                      help='Engine download: put back the version this replaced')
    mode.add_argument('--auto', choices=('on', 'off', 'status'),
                      help='Opt-in: update daily with a systemd timer (on), stop (off), or show it (status)')
    p.add_argument('--to', default='', metavar='VERSION', help='Install this version, newer or older')
    p.add_argument('--yes', '-y', action='store_true', help="Don't ask first")
    p.add_argument('--no-restart', action='store_true',
                   help="Don't restart the service (the engine download is then only staged, and takes over "
                        'at the next update you run)')
    p.add_argument('--service', action='append', default=[], metavar='NAME',
                   help='The systemd service to restart, `user:NAME` for one of your own '
                        '(default: the running ones that run this install)')
    p.add_argument('--at', default='', metavar='HH:MM',
                   help=f'With --auto on: the time of day to check (default {DEFAULT_TIME}, server time)')
    p.add_argument('--stamp', default='', help=argparse.SUPPRESS)
    p.set_defaults(func=command)


def validate(args) -> None:
    if args.to and (args.rollback or args.auto):
        raise UpdateError('--to installs a version; it does not go with --rollback or --auto.')
    if args.at and args.auto != 'on':
        raise UpdateError('--at only goes with --auto on.')
    if args.auto in ('off', 'status') and (args.service or args.no_restart):
        raise UpdateError(f'--auto {args.auto} takes no --service or --no-restart.')
    if args.check and (args.service or args.no_restart or args.stamp):
        raise UpdateError('--check only looks; it takes no --service or --no-restart.')


def _confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin or not sys.stdin.isatty():
        print('Nobody can answer here: add --yes to go ahead.', file=sys.stderr)
        return False
    try:
        return input(f'{question} [y/N] ').strip().lower() in ('y', 'yes')
    except EOFError:
        return False


def _user_name(uid: int | None) -> str:
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name if uid is not None else ''
    except (ImportError, KeyError):
        return str(uid)


def _mixed_owner_message(install: Install) -> str:
    return (f'{install.root} and the folders above it can be changed by more than one account, so this '
            'command will not update it as root or set up a timer for it. Make one account (root, or the '
            'service account) own the install and its folders, then run this again.')


def _explain_unsupported(install: Install, read_only: bool) -> str:
    if install.kind == 'desktop':
        return 'The desktop app updates itself: use Check for updates in its Settings.'
    if install.kind == 'source':
        return ('This runs from a source checkout or an editable install: update it with git pull '
                '(and reinstall its dependencies).')
    if read_only:
        return ''
    if install.owner_uid is None:
        return _mixed_owner_message(install)
    if install.owner_uid == 0 and not is_root():
        return f'This install belongs to root: run it with sudo ({_prog(install)} update).'
    if is_root() and install.owner_uid != 0:
        user = _user_name(install.owner_uid)
        return (f'This install belongs to {user}, so run the command as {user}, not as root (root would run '
                f'code {user} can change). For example: sudo -u {user} {install.command or _prog(install)} update. '
                'It asks sudo only for the steps that need root (restarting a system service, the timer).')
    return ''


def _prog(install: Install) -> str:
    return 'cognitrix-engine' if install.from_release else 'cognitrix'


def _write_stamp(path: Path, version: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'{version} {int(time.time())}\n', encoding='utf-8')
        return True
    except OSError as exc:
        print(f'Could not write {path}: {exc}. The service was not restarted.', file=sys.stderr)
        return False


def _latest(install: Install, to: str) -> tuple[str, dict]:
    if install.from_release:
        release = release_info(to)
        return str(release.get('tag_name') or '').lstrip('vV'), release
    return pypi_version(to), {}


def run(args) -> int:
    log = print
    validate(args)
    install = detect_install()
    read_only = bool(args.check or args.auto == 'status')
    unsupported = _explain_unsupported(install, read_only)
    if unsupported:
        raise UpdateError(unsupported)

    if args.auto == 'status':
        return auto_status(install, log)
    if args.auto == 'off':
        auto_off(install, log)
        return 0
    if args.auto == 'on':
        at = _valid_time(args.at or DEFAULT_TIME)
        services = [] if args.no_restart else (named_services(args.service) or find_services(install))
        auto_on(install, services, at, log, no_restart=args.no_restart)
        return 0

    if args.check:
        target, release = _latest(install, args.to)
        if not target:
            raise UpdateError('Could not tell which version is the newest.')
        if not (is_newer(target, install.version) if not args.to else not same_version(target, install.version)):
            log(f'Cognitrix {install.version} is up to date.')
            return 0
        if install.from_release:
            try:
                release_asset(release, install.kind, machine_arch(), target)
            except UpdateError as exc:
                log(f'Cognitrix {target} is out, but it can not be installed here yet: {exc}')
                return 0
        log(f'Cognitrix {target} is available (this is {install.version}). Install it with: '
            f'{"sudo " if install.owner_uid == 0 and not install.python else ""}{_prog(install)} update')
        return UPDATE_AVAILABLE

    if args.no_restart:
        services = []
    elif args.stamp:
        # The timer of an install a user owns: root restarts the system services
        # (it watches the stamp); this run restarts only the user's own ones.
        services = [s for s in named_services(args.service) if s.user]
    else:
        services = named_services(args.service) or find_services(install)

    if args.rollback:
        if install.kind != 'engine' or install.root is None:
            raise UpdateError('--rollback works for the engine download. For a package, install the old '
                              'version with --to VERSION.')
        if not _confirm(f'Put the previous version of {install.root} back?', args.yes):
            return 1
        with install_lock(install):
            rollback_engine(install.root, log)
            return 0 if settle_restarts(install, services, log) else 1

    with install_lock(install):
        return _update(install, args, services, log)


def _update(install: Install, args, services: list[Service], log) -> int:
    # Under the lock: what is installed now (another run may have just updated it).
    current = install.version
    if install.kind == 'engine' and install.root is not None:
        current = engine_version(install.root / ENGINE_TOP) or current
    target, release = _latest(install, args.to)
    if not target:
        raise UpdateError('Could not tell which version is the newest.')

    owed = [s for s in restarts_owed(install) if not args.no_restart]
    up_to_date = same_version(target, current) if args.to else not is_newer(target, current)
    pending = pending_folder(install.root) if install.kind == 'engine' and install.root else None
    staged = (pending is not None and (pending / ENGINE_TOP).is_file()
              and same_version(engine_version(pending / ENGINE_TOP), target))
    if up_to_date:
        if pending is not None and pending.exists():
            shutil.rmtree(pending, ignore_errors=True)
        log(f'Cognitrix {current} is ' + ('already installed.' if args.to else 'up to date.'))
        if owed:
            log('The last update could not restart its service; restarting it now.')
            return 0 if settle_restarts(install, owed, log) else 1
        return 0

    restart_note = f' and restart {", ".join(s.name for s in services)}' if services else ''
    if not _confirm(f'Update Cognitrix {current} to {target}{restart_note}?', args.yes):
        return 1

    if install.from_release:
        if not staged:
            arch = machine_arch()
            folder = Path(tempfile.mkdtemp(prefix='cognitrix-update-'))
            try:
                path = fetch_verified(release, install.kind, arch, target, folder, log)
                if install.kind == 'engine':
                    stage_engine(path, install.root, target)
                else:
                    install_package(path, install, target, log)
            finally:
                shutil.rmtree(folder, ignore_errors=True)
        if install.kind == 'engine':
            if args.no_restart:
                # Swapping the folder under a running engine would have it serve
                # the new UI files and start new-version workers before it restarts.
                log(f'Staged {target} in {pending_folder(install.root)}. It takes over the next time you run '
                    f'{_prog(install)} update (that restarts the service).')
                return 0
            activate_engine(install.root, log)
            log(f'Installed {target} in {install.root} (the old version is kept in '
                f'{previous_folder(install.root)}).')
        installed = target
    else:
        installed = upgrade_python(install, target, bool(args.to), log)
        if not installed:
            raise UpdateError('The upgrade finished, but the installed version could not be read.')
        if args.to and not same_version(installed, target):
            raise UpdateError(f'The upgrade finished, but {installed} is installed, not {target}.')
        if not args.to and is_newer(target, installed):
            raise UpdateError(f'The upgrade finished, but {installed} is installed, not {target} (the package '
                              'index you use may not have it yet).')
        log(f'Installed {installed}.' + (' The running service keeps the old code until it restarts.'
                                         if args.no_restart else ''))

    ok = True
    if args.stamp:
        # A timer for an install a user owns: root restarts the system services
        # when it sees this stamp.
        ok = _write_stamp(Path(args.stamp), installed)
    to_restart = list(dict.fromkeys(services + owed))
    if to_restart:
        ok = settle_restarts(install, to_restart, log) and ok
    elif not args.no_restart and not args.stamp:
        log('No running service runs this install, so nothing was restarted. If Cognitrix runs here, '
            'restart it now.')
    return 0 if ok else 1


def command(args) -> None:
    """The `update` subcommand for both CLIs; exits with its code."""
    try:
        code = run(args)
    except UpdateError as exc:
        print(str(exc), file=sys.stderr)
        code = 1
    except KeyboardInterrupt:
        code = 130
    sys.exit(code)
