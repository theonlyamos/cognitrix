"""``cognitrix-engine update`` / ``cognitrix update``: update a headless install.

The desktop app updates itself (Tauri's updater). A server has no such thing:
it runs the engine download from the GitHub release (unpacked into a folder
such as /opt/cognitrix-engine), the desktop app's .deb or .rpm, or the Python
package (``uv tool install cognitrix``, pipx or pip). This command works out
which one it is, finds the newest version, checks what it downloads, puts it
in place and restarts the systemd service that runs it.

    cognitrix-engine update              # update now (asks first on a terminal)
    cognitrix-engine update --check      # only say whether there's a newer version
    cognitrix-engine update --to 0.7.24  # install that version (also to go back)
    cognitrix-engine update --rollback   # engine download: put the previous version back
    cognitrix-engine update --auto on    # check daily (a systemd timer) and update
    cognitrix-engine update --auto off   # stop that
    cognitrix-engine update --auto status

Checks, for downloads from a GitHub release: the file's SHA-256 must match the
checksum GitHub lists for it (its ``digest``, read over HTTPS from the API),
and when this build knows the release signing key (the desktop updater's
public key, built in by desktop/scripts/build_engine.py, or
COGNITRIX_UPDATE_PUBKEY), the file's ``.sig`` must be a valid signature by
that key. Without a checksum, or with a key but no valid signature, nothing is
installed. Python package installs are fetched by uv, pipx or pip from PyPI.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import shutil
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

UNIT = 'cognitrix-update'
UNIT_DIR = Path('/etc/systemd/system')
STAMP_DIR = Path('/var/lib') / UNIT
DEFAULT_TIME = '04:00'

ENGINE_TOP = 'cognitrix-engine'


class UpdateError(Exception):
    """Something the person needs to see; nothing was changed unless it says so."""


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
    owner_uid: int | None = None  # Python installs: who owns the environment
    needles: list[Path] = field(default_factory=list)  # paths that mark a process as this install

    @property
    def from_release(self) -> bool:
        return self.kind in ('engine', 'deb', 'rpm')

    @property
    def python(self) -> bool:
        return self.kind in ('uv', 'pipx', 'pip')


def current_version() -> str:
    from cognitrix.config import VERSION
    return VERSION


def _run_quiet(cmd: list[str], timeout: float = 30) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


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


def detect_install() -> Install:
    version = current_version()
    if getattr(sys, 'frozen', False):
        exe = Path(sys.executable).resolve()
        if not sys.platform.startswith('linux'):
            return Install('desktop', version, root=exe.parent, command=exe)
        kind, package = _package_owning(exe)
        if kind:
            return Install(kind, version, root=exe.parent, package=package, command=exe, needles=[exe.parent])
        # A service still on the folder an earlier update moved aside counts too.
        return Install('engine', version, root=exe.parent, command=exe,
                       needles=[exe.parent, previous_folder(exe.parent)])

    prefix = Path(sys.prefix).resolve()
    script = prefix / 'bin' / PACKAGE
    command = script if script.is_file() else None
    needles = [prefix]
    if _is_source_install():
        return Install('source', version, root=prefix, command=command, needles=needles)
    text = prefix.as_posix()
    if '/uv/tools/' in text:
        kind = 'uv'
    elif '/pipx/venvs/' in text:
        kind = 'pipx'
    else:
        kind = 'pip'
    try:
        owner = prefix.stat().st_uid
    except OSError:
        owner = None
    return Install(kind, version, root=prefix, command=command, owner_uid=owner, needles=needles)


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


def machine_arch() -> str:
    machine = platform.machine().lower()
    if machine in ('x86_64', 'amd64'):
        return 'x86_64'
    if machine in ('aarch64', 'arm64'):
        return 'aarch64'
    raise UpdateError(f'There are no Linux downloads for this processor ({machine}).')


def asset_pattern(kind: str, arch: str) -> re.Pattern:
    if kind == 'engine':
        return re.compile(rf'^cognitrix-engine-[^/]+-linux-{arch}\.tar\.gz$')
    if kind == 'deb':
        deb_arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}[arch]
        return re.compile(rf'^Cognitrix_[^/]+_{deb_arch}\.deb$')
    if kind == 'rpm':
        return re.compile(rf'^Cognitrix-[^/]+\.{arch}\.rpm$')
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
    """Raise UpdateError unless sig_text is a valid minisign signature of path by the key."""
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
    # for a different download (an older version, another architecture) is no good.
    match = re.search(r'(?:^|\s)file:(\S+)', trusted)
    if expected_name and match and match.group(1) != expected_name:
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


def fetch_verified(release: dict, kind: str, arch: str, folder: Path, log=print) -> Path:
    """Download this install's file from the release into folder and check it."""
    pattern = asset_pattern(kind, arch)
    assets = release.get('assets') or []
    matches = [a for a in assets if pattern.match(a.get('name', ''))]
    if not matches:
        raise UpdateError(f'Release {release.get("tag_name")} has no download for this machine '
                          f'({kind}, {arch}).')
    asset = matches[0]
    name = asset['name']
    digest = str(asset.get('digest') or '')
    if not digest.startswith('sha256:'):
        raise UpdateError(f'GitHub lists no checksum for {name}, so it was not installed.')
    dest = folder / name
    log(f'Downloading {name} ({int(asset.get("size") or 0) / 1e6:.0f} MB)...')
    got = download(asset['browser_download_url'], dest)
    if got != digest.split(':', 1)[1].lower():
        dest.unlink(missing_ok=True)
        raise UpdateError(f'{name} does not match its published SHA-256 checksum. Nothing was installed.')
    pubkey = trusted_public_key()
    if pubkey:
        sig_asset = next((a for a in assets if a.get('name') == name + '.sig'), None)
        if sig_asset is None:
            raise UpdateError(f'{name} has no signature in the release, and this install checks signatures. '
                              'Nothing was installed.')
        sig_path = folder / sig_asset['name']
        download(sig_asset['browser_download_url'], sig_path)
        verify_signature(dest, sig_path.read_text(encoding='utf-8'), pubkey, expected_name=name)
        log('Checked the SHA-256 checksum and the release signature.')
    else:
        log('Checked the SHA-256 checksum (this build has no signing key to check a signature with).')
    return dest


# --------------------------------------------------------------------------
# Putting it in place


def _safe_members(tar: tarfile.TarFile) -> None:
    for member in tar.getmembers():
        name = member.name
        if name.startswith('/') or '..' in Path(name).parts:
            raise UpdateError(f'The download holds an unsafe path ({name}).')
        if Path(name).parts[0] != ENGINE_TOP:
            raise UpdateError(f'The download is not an engine folder ({name}).')


def _chown_tree(path: Path, uid: int, gid: int) -> None:
    os.chown(path, uid, gid, follow_symlinks=False)
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            os.chown(os.path.join(dirpath, name), uid, gid, follow_symlinks=False)


def previous_folder(root: Path) -> Path:
    return root.with_name(root.name + '.previous')


def install_engine(archive: Path, root: Path, expected: str, log=print) -> None:
    """Unpack the engine next to root, check it runs, then swap the folders.

    The running engine keeps its open files, so it carries on until it's
    restarted. The old folder stays as <root>.previous for --rollback."""
    parent = root.parent
    if not os.access(parent, os.W_OK) or not os.access(root, os.W_OK):
        raise UpdateError(f'No permission to replace {root}. Run this with sudo.')
    staging = Path(tempfile.mkdtemp(prefix=f'.{root.name}-new-', dir=parent))
    try:
        with tarfile.open(archive, 'r:gz') as tar:
            _safe_members(tar)
            if hasattr(tarfile, 'data_filter'):
                tar.extractall(staging, filter='data')
            else:  # Python < 3.12; the members were checked above
                tar.extractall(staging)  # noqa: S202
        new = staging / ENGINE_TOP
        exe = new / ENGINE_TOP
        if not exe.is_file():
            raise UpdateError('The download has no cognitrix-engine program in it.')
        res = _run_quiet([str(exe), '--version'], timeout=180)
        out = '' if res is None else (res.stdout + res.stderr)
        started = res is not None and res.returncode == 0 and expected in out
        if not started and res is not None and res.returncode != 0 and 'usage:' in out:
            # Engines before 0.7.26 have no --version (going back with --to):
            # they still have to start and answer --help.
            helped = _run_quiet([str(exe), '--help'], timeout=180)
            started = helped is not None and helped.returncode == 0
        if not started:
            detail = out.strip()[-300:]
            raise UpdateError(f'The new engine did not start ({detail or "no output"}). Nothing was changed.')
        st = root.stat()
        if hasattr(os, 'geteuid') and os.geteuid() == 0 and (st.st_uid, st.st_gid) != (0, 0):
            _chown_tree(new, st.st_uid, st.st_gid)
        os.chmod(new, st.st_mode & 0o7777)
        previous = previous_folder(root)
        if previous.exists():
            shutil.rmtree(previous)
        os.rename(root, previous)
        try:
            os.rename(new, root)
        except OSError:
            os.rename(previous, root)
            raise
        log(f'Installed {expected} in {root} (the old version is kept in {previous}).')
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def rollback_engine(root: Path, log=print) -> None:
    previous = previous_folder(root)
    if not (previous / ENGINE_TOP).is_file():
        raise UpdateError(f'There is no previous version to go back to ({previous}).')
    if not os.access(root.parent, os.W_OK):
        raise UpdateError(f'No permission to change {root.parent}. Run this with sudo.')
    swap = root.with_name(root.name + '.swap')
    if swap.exists():
        shutil.rmtree(swap)
    os.rename(root, swap)
    os.rename(previous, root)
    os.rename(swap, previous)
    log(f'Put the previous version back in {root}; the newer one is now in {previous}.')


def install_package(path: Path, kind: str, log=print) -> None:
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        raise UpdateError('Installing the package needs root. Run this with sudo.')
    if kind == 'deb':
        tool = shutil.which('apt-get')
        cmd = [tool, 'install', '-y', '--allow-downgrades', str(path)] if tool else ['dpkg', '-i', str(path)]
        env = {**os.environ, 'DEBIAN_FRONTEND': 'noninteractive'}
    else:
        tool = shutil.which('dnf') or shutil.which('yum') or shutil.which('zypper')
        if tool and tool.endswith('zypper'):
            cmd = [tool, '--non-interactive', 'install', '--allow-unsigned-rpm', '--oldpackage', str(path)]
        elif tool:
            cmd = [tool, 'install', '-y', str(path)]
        else:
            cmd = ['rpm', '-U', '--oldpackage', str(path)]
        env = dict(os.environ)
    log('+ ' + ' '.join(cmd))
    res = subprocess.run(cmd, env=env)
    if res.returncode != 0:
        raise UpdateError(f'{Path(cmd[0]).name} failed (exit {res.returncode}).')


def _owner_env(uid: int | None) -> tuple[dict, dict]:
    """subprocess kwargs to run as the environment's owner when we're root and it isn't."""
    env = dict(os.environ)
    if uid is None or not hasattr(os, 'geteuid') or os.geteuid() != 0 or uid == 0:
        return {}, env
    import pwd

    entry = pwd.getpwuid(uid)
    env.update(HOME=entry.pw_dir, USER=entry.pw_name, LOGNAME=entry.pw_name)
    env.pop('XDG_RUNTIME_DIR', None)
    path = env.get('PATH', '')
    extra = [os.path.join(entry.pw_dir, '.local', 'bin'), os.path.join(entry.pw_dir, '.cargo', 'bin')]
    env['PATH'] = os.pathsep.join(extra + ([path] if path else []))
    return {'user': uid, 'group': entry.pw_gid, 'extra_groups': [], 'cwd': entry.pw_dir}, env


def python_upgrade_command(install: Install, version: str, env: dict) -> list[str]:
    spec = f'{PACKAGE}=={version}' if version else PACKAGE
    path = env.get('PATH')
    if install.kind == 'uv':
        uv = shutil.which('uv', path=path)
        if not uv:
            raise UpdateError("This is a uv tool install, but uv isn't on the PATH.")
        return [uv, 'tool', 'install', '--force', spec] if version else [uv, 'tool', 'upgrade', PACKAGE]
    if install.kind == 'pipx':
        pipx = shutil.which('pipx', path=path)
        if not pipx:
            raise UpdateError("This is a pipx install, but pipx isn't on the PATH.")
        return [pipx, 'install', '--force', spec] if version else [pipx, 'upgrade', PACKAGE]
    cmd = [sys.executable, '-m', 'pip', 'install', '--upgrade', spec]
    if sys.prefix == sys.base_prefix:
        import site

        user_site = site.getusersitepackages() if hasattr(site, 'getusersitepackages') else ''
        import cognitrix

        if user_site and Path(cognitrix.__file__).resolve().is_relative_to(Path(user_site).resolve()):
            cmd.append('--user')
    return cmd


def upgrade_python(install: Install, version: str, log=print) -> str:
    kwargs, env = _owner_env(install.owner_uid)
    cmd = python_upgrade_command(install, version, env)
    log('+ ' + ' '.join(cmd))
    res = subprocess.run(cmd, env=env, **kwargs)
    if res.returncode != 0:
        raise UpdateError(f'{Path(cmd[0]).name} failed (exit {res.returncode}).')
    probe = _run_quiet([sys.executable, '-c', 'import importlib.metadata as m; print(m.version("cognitrix"))'])
    return probe.stdout.strip() if probe is not None and probe.returncode == 0 else ''


# --------------------------------------------------------------------------
# The systemd service that runs it


def systemd_running() -> bool:
    return bool(shutil.which('systemctl')) and Path('/run/systemd/system').is_dir()


def _proc_paths(pid: int) -> list[Path]:
    paths: list[Path] = []
    try:
        paths.append(Path(os.readlink(f'/proc/{pid}/exe')))
    except OSError:
        pass
    try:
        raw = Path(f'/proc/{pid}/cmdline').read_bytes()
    except OSError:
        raw = b''
    for arg in raw.split(b'\0')[:3]:
        text = arg.decode('utf-8', 'replace')
        if text.startswith('/'):
            paths.append(Path(text))
            try:
                paths.append(Path(text).resolve())
            except OSError:
                pass
    return paths


def _under(path: Path, roots: list[Path]) -> bool:
    for root in roots:
        try:
            if path == root or path.is_relative_to(root):
                return True
        except ValueError:
            continue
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


def find_services(install: Install, user: bool = False) -> list[str]:
    """Running systemd services whose main process is this install."""
    if not systemd_running() or not install.needles:
        return []
    base = ['systemctl'] + (['--user'] if user else [])
    listed = _run_quiet(base + ['list-units', '--type=service', '--state=running', '--no-legend', '--plain'])
    if listed is None or listed.returncode != 0:
        return []
    names = [line.split()[0] for line in listed.stdout.splitlines() if line.strip()]
    names = [n for n in names if not n.startswith(UNIT)]
    if not names:
        return []
    shown = _run_quiet(base + ['show', '-p', 'Id', '-p', 'MainPID'] + names)
    if shown is None or shown.returncode != 0:
        return []
    found = []
    for unit in parse_show(shown.stdout):
        pid = int(unit.get('MainPID') or 0)
        if pid <= 0 or pid == os.getpid():
            continue
        if any(_under(p, install.needles) for p in _proc_paths(pid)):
            found.append(unit.get('Id', ''))
    return [f for f in found if f]


def restart_services(services: list[str], log=print) -> bool:
    ok = True
    for name in services:
        res = _run_quiet(['systemctl', '--no-ask-password', 'restart', name], timeout=180)
        if res is not None and res.returncode == 0:
            log(f'Restarted {name}.')
        else:
            ok = False
            detail = '' if res is None else res.stderr.strip()
            log(f'Could not restart {name}{": " + detail if detail else ""}. Run: sudo systemctl restart {name}')
    return ok


# --------------------------------------------------------------------------
# Opt-in auto-update (a systemd timer)


def _valid_time(text: str) -> str:
    if not re.fullmatch(r'([01]?\d|2[0-3]):[0-5]\d', text or ''):
        raise UpdateError(f'--at takes a time like 04:00, not {text!r}.')
    hour, minute = text.split(':')
    return f'{int(hour):02d}:{minute}'


def unit_files(install: Install, services: list[str], at: str) -> dict[str, str]:
    """The systemd units that run `update --yes` once a day.

    Engine downloads and packages update as root. A Python install belongs
    to a user, so its update runs as that user (root never runs code that
    user can change), and a separate root unit restarts the service when the
    update leaves a mark in /var/lib/cognitrix-update."""
    if install.command is None:
        raise UpdateError("Can't tell which program to run for updates here.")
    command = str(install.command)
    as_user = install.python and install.owner_uid not in (None, 0)
    args = [command, 'update', '--yes']
    service_lines = [
        '[Unit]',
        'Description=Update Cognitrix',
        'Wants=network-online.target',
        'After=network-online.target',
        '',
        '[Service]',
        'Type=oneshot',
    ]
    files: dict[str, str] = {}
    if as_user:
        import pwd

        user = pwd.getpwuid(install.owner_uid).pw_name
        args += ['--no-restart', '--stamp', str(STAMP_DIR / 'updated')]
        service_lines += [f'User={user}', f'StateDirectory={UNIT}']
        if services:
            files[f'{UNIT}-restart.path'] = '\n'.join([
                '[Unit]',
                'Description=Restart Cognitrix after an update',
                '',
                '[Path]',
                f'PathChanged={STAMP_DIR / "updated"}',
                f'Unit={UNIT}-restart.service',
                '',
                '[Install]',
                'WantedBy=multi-user.target',
                '',
            ])
            files[f'{UNIT}-restart.service'] = '\n'.join([
                '[Unit]',
                'Description=Restart Cognitrix after an update',
                '',
                '[Service]',
                'Type=oneshot',
                'ExecStart=/usr/bin/env systemctl restart ' + ' '.join(services),
                '',
            ])
    else:
        args += [arg for name in services for arg in ('--service', name)]
        if not services:
            args.append('--no-restart')
    service_lines += ['ExecStart=' + ' '.join(_systemd_quote(a) for a in args), '']
    files[f'{UNIT}.service'] = '\n'.join(service_lines)
    files[f'{UNIT}.timer'] = '\n'.join([
        '[Unit]',
        'Description=Check for Cognitrix updates daily',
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


def _systemd_quote(arg: str) -> str:
    if re.fullmatch(r'[A-Za-z0-9_@%+=:,./-]+', arg):
        return arg
    return '"' + arg.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _need_root_and_systemd() -> None:
    if not systemd_running():
        raise UpdateError('Auto-update uses a systemd timer, and systemd is not running here.')
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        raise UpdateError('Turning auto-update on or off needs root. Run this with sudo.')


def auto_on(install: Install, services: list[str], at: str, log=print) -> None:
    _need_root_and_systemd()
    files = unit_files(install, services, at)
    for name in _all_unit_names():
        if name not in files:
            _remove_unit(name)
    for name, text in files.items():
        (UNIT_DIR / name).write_text(text, encoding='utf-8')
    subprocess.run(['systemctl', 'daemon-reload'], check=False)
    to_enable = [f'{UNIT}.timer'] + ([f'{UNIT}-restart.path'] if f'{UNIT}-restart.path' in files else [])
    res = subprocess.run(['systemctl', 'enable', '--now', *to_enable])
    if res.returncode != 0:
        raise UpdateError('systemctl could not turn the timer on.')
    log(f'Auto-update is on: every day around {at} (within 30 minutes), this checks for a new version '
        'and installs it.')
    if services:
        log('After an update it restarts: ' + ', '.join(services) + '.')
    else:
        log('No running Cognitrix service was found, so nothing is restarted after an update. '
            'Pass --service NAME to name it.')


def _all_unit_names() -> list[str]:
    return [f'{UNIT}.timer', f'{UNIT}.service', f'{UNIT}-restart.path', f'{UNIT}-restart.service']


def _remove_unit(name: str) -> None:
    path = UNIT_DIR / name
    if path.exists():
        subprocess.run(['systemctl', 'disable', '--now', name], capture_output=True, check=False)
        path.unlink(missing_ok=True)


def auto_off(log=print) -> None:
    _need_root_and_systemd()
    found = any((UNIT_DIR / n).exists() for n in _all_unit_names())
    for name in _all_unit_names():
        _remove_unit(name)
    subprocess.run(['systemctl', 'daemon-reload'], check=False)
    log('Auto-update is off.' if found else 'Auto-update was not on.')


def auto_status(log=print) -> int:
    timer = UNIT_DIR / f'{UNIT}.timer'
    if not timer.exists():
        log('Auto-update is off. Turn it on with: sudo cognitrix-engine update --auto on '
            '(or `cognitrix update --auto on` for the Python package).')
        return 0
    enabled = _run_quiet(['systemctl', 'is-enabled', f'{UNIT}.timer'])
    state = enabled.stdout.strip() if enabled is not None else 'unknown'
    log(f'Auto-update is {"on" if state == "enabled" else "set up but " + state}.')
    shown = _run_quiet(['systemctl', 'show', '-p', 'NextElapseUSecRealtime', '-p', 'LastTriggerUSec',
                        f'{UNIT}.timer'])
    if shown is not None and shown.returncode == 0:
        for unit in parse_show(shown.stdout):
            if unit.get('NextElapseUSecRealtime'):
                log(f'Next check: {unit["NextElapseUSecRealtime"]}')
            if unit.get('LastTriggerUSec') and unit['LastTriggerUSec'] != 'n/a':
                log(f'Last check: {unit["LastTriggerUSec"]}')
    last = _run_quiet(['systemctl', 'show', '-p', 'Result', f'{UNIT}.service'])
    if last is not None and last.returncode == 0 and 'Result=' in last.stdout:
        result = last.stdout.strip().split('=', 1)[1]
        log(f'Last result: {result} (details: journalctl -u {UNIT})')
    return 0


# --------------------------------------------------------------------------
# The command


def add_parser(subparsers, engine: bool = False) -> None:
    prog_hint = 'cognitrix-engine' if engine else 'cognitrix'
    p = subparsers.add_parser(
        'update', help='Update this install to the newest version (servers; the desktop app updates itself)',
        description=f'Update this install of Cognitrix and restart its service. '
                    f'`{prog_hint} update --auto on` checks every day instead.')
    p.add_argument('--check', action='store_true', help='Only say whether a newer version exists '
                   f'(exit code {UPDATE_AVAILABLE} when one does)')
    p.add_argument('--to', default='', metavar='VERSION', help='Install this version, newer or older')
    p.add_argument('--yes', '-y', action='store_true', help="Don't ask first")
    p.add_argument('--no-restart', action='store_true', help="Don't restart the service afterwards")
    p.add_argument('--service', action='append', default=[], metavar='NAME',
                   help='The systemd service to restart (default: the running ones that use this install)')
    p.add_argument('--rollback', action='store_true',
                   help='Engine download: put back the version this replaced')
    p.add_argument('--auto', choices=('on', 'off', 'status'),
                   help='Opt-in: update daily with a systemd timer (on), stop (off), or show it (status)')
    p.add_argument('--at', default=DEFAULT_TIME, metavar='HH:MM',
                   help=f'With --auto on: the time of day to check (default {DEFAULT_TIME}, server time)')
    p.add_argument('--stamp', default='', help=argparse.SUPPRESS)
    p.set_defaults(func=command)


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


def _explain_unsupported(install: Install) -> str:
    if install.kind == 'desktop':
        return 'The desktop app updates itself: use Check for updates in its Settings.'
    if install.kind == 'source':
        return ('This runs from a source checkout or an editable install: update it with git pull '
                '(and reinstall its dependencies).')
    return ''


def run(args) -> int:
    log = print
    if args.auto == 'status':
        return auto_status(log)
    if args.auto == 'off':
        auto_off(log)
        return 0

    install = detect_install()
    unsupported = _explain_unsupported(install)
    if unsupported:
        raise UpdateError(unsupported)

    if args.auto == 'on':
        at = _valid_time(args.at)
        services = list(args.service) or find_services(install)
        auto_on(install, services, at, log)
        return 0

    if args.rollback:
        if install.kind != 'engine' or install.root is None:
            raise UpdateError('--rollback works for the engine download. For a package, install the old '
                              'version with --to VERSION.')
        services = [] if args.no_restart else (list(args.service) or find_services(install))
        if not _confirm(f'Put the previous version of {install.root} back?', args.yes):
            return 1
        rollback_engine(install.root, log)
        if services:
            restart_services(services, log)
        return 0

    if install.from_release:
        release = release_info(args.to)
        target = str(release.get('tag_name') or '').lstrip('vV')
    else:
        release = {}
        target = pypi_version(args.to)
    if not target:
        raise UpdateError('Could not tell which version is the newest.')

    current = install.version
    if not args.to and not is_newer(target, current):
        log(f'Cognitrix {current} is up to date.')
        return 0
    if args.to and target.lstrip('vV') == current.lstrip('vV'):
        log(f'Cognitrix {current} is already installed.')
        return 0
    if args.check:
        log(f'Cognitrix {target} is available (this is {current}). Install it with: '
            f'{"sudo " if install.from_release else ""}{_prog(install)} update')
        return UPDATE_AVAILABLE

    services = [] if args.no_restart else (list(args.service) or find_services(install))
    restart_note = f' and restart {", ".join(services)}' if services else ''
    if not _confirm(f'Update Cognitrix {current} to {target}{restart_note}?', args.yes):
        return 1

    if install.from_release:
        arch = machine_arch()
        folder = Path(tempfile.mkdtemp(prefix='cognitrix-update-'))
        try:
            path = fetch_verified(release, install.kind, arch, folder, log)
            if install.kind == 'engine':
                with _engine_lock(install.root):
                    install_engine(path, install.root, target, log)
            else:
                install_package(path, install.kind, log)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        installed = target
    else:
        installed = upgrade_python(install, args.to, log) or target
        if installed.lstrip('vV') == current.lstrip('vV'):
            log(f'Still {current} after the upgrade (the newest PyPI release may not have reached the '
                'package index you use yet).')
            return 0
        log(f'Installed {installed}.')

    if args.stamp:
        _write_stamp(Path(args.stamp), installed)
    if services:
        restart_services(services, log)
    elif not args.no_restart:
        log('No running service uses this install, so nothing was restarted. If Cognitrix runs here, '
            'restart it now.')
    return 0


def _prog(install: Install) -> str:
    return 'cognitrix-engine' if install.from_release else 'cognitrix'


def _write_stamp(path: Path, version: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'{version} {int(time.time())}\n', encoding='utf-8')
    except OSError as exc:
        print(f'Could not write {path}: {exc}', file=sys.stderr)


class _engine_lock:
    """One update at a time for an engine folder (a timer and a person at once)."""

    def __init__(self, root: Path | None):
        self.path = None if root is None else root.with_name(f'.{root.name}.update-lock')
        self.fh = None

    def __enter__(self):
        if self.path is None:
            return self
        import fcntl

        self.fh = open(self.path, 'w')
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.fh.close()
            raise UpdateError('Another update of this install is running.') from exc
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            self.fh.close()
            try:
                self.path.unlink()
            except OSError:
                pass
        return False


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
