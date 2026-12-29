"""Which version of each coding agent CLI is installed, which is the latest,
and updating one when the person asks.

Modelled on T3 Code (pingdotgg/t3code, packages/provider-core/src/server/
maintenanceResolver.ts): the installed version comes from ``<cli> --version``;
who installed the CLI (npm, a native installer, Homebrew, bun, ...) comes from
where the program on PATH really lives; the update runs that same installer's
own update command, so the copy Cognitrix starts is the copy that gets
updated. Installs we can't update safely (Nix, WinGet, Chocolatey, Scoop,
mise, MacPorts, or an unknown place) show the version that is out and the
command to run by hand.

* Latest versions: the npm registry for npm-style installs; Claude Code's and
  Codex's own release channels for their native installers; the Antigravity
  CLI's release manifest (the same one its install script reads). Kept an hour
  (a minute when the lookup failed).
* Updates never start on their own: the person presses Update (Settings ›
  Models and keys › Coding agent CLIs). One runs at a time; each has a
  generous time limit rather than none, and its output is kept for the page.
* The Antigravity CLI has no package manager: Cognitrix downloads the build
  named in its manifest, checks its SHA-512 and swaps it in beside the old one
  (as its install script does). It also updates itself when it runs.

The agents' sandbox computer has its own copies, baked into its image;
``sandbox_versions`` reads them, and they update with the computer's image.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cognitrix.providers import harness, harness_pool

logger = logging.getLogger('cognitrix.log')

NPM_PACKAGES = {
    'claude-code': '@anthropic-ai/claude-code',
    'codex': '@openai/codex',
    'copilot-cli': '@github/copilot',
    'opencode': 'opencode-ai',
}
OPENCODE_2_PACKAGE = '@opencode/cli'
"""OpenCode 2.x moved to a new package; an install is only ever updated along
its own line (as T3 Code does)."""
BREW_NAMES = {'claude-code': 'claude-code', 'codex': 'codex',
              'copilot-cli': 'copilot-cli', 'opencode': 'opencode', 'antigravity-cli': 'antigravity-cli'}

CLAUDE_LATEST_URL = 'https://downloads.claude.ai/claude-code-releases/latest'
CODEX_LATEST_URL = 'https://releases.openai.com/codex/channels/latest'
AGY_MANIFEST_URL = 'https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/{platform}.json'
AGY_DOWNLOAD_HOSTS = ('storage.googleapis.com',)
NPM_LATEST_URL = 'https://registry.npmjs.org/{package}/latest'

LATEST_TTL = 60 * 60
LATEST_FAILED_TTL = 60
PROBE_TTL = 10 * 60
LOOKUP_TIMEOUT = 6
VERSION_TIMEOUT = 15
UPDATE_TIMEOUT = 30 * 60
"""An installer stopped halfway can leave a broken install, so this is long:
it only catches one that hangs."""
OUTPUT_CHARS = 6000

_VERSION_RE = re.compile(r'\bv?(\d+\.\d+\.\d+)\b')


# --- versions ---------------------------------------------------------------------

def parse_version(text: str) -> str | None:
    match = _VERSION_RE.search(text or '')
    return match.group(1) if match else None


def version_key(version: str | None) -> tuple[int, ...]:
    if not version:
        return ()
    return tuple(int(p) for p in re.findall(r'\d+', version.split('-')[0].split('+')[0])[:3])


def is_behind(installed: str | None, latest: str | None) -> bool:
    if not installed or not latest:
        return False
    return version_key(installed) < version_key(latest)


def _run(argv: list[str], timeout: float, env: dict[str, str] | None = None) -> tuple[int, str]:
    from cognitrix.common.shell import _group_kwargs, child_env

    full_env = child_env()
    full_env.update(env or {})
    got = subprocess.run(argv, capture_output=True, timeout=timeout, env=full_env,  # noqa: S603
                         stdin=subprocess.DEVNULL, **_group_kwargs())
    text = (got.stdout + b'\n' + got.stderr).decode('utf-8', 'replace')
    return got.returncode, text


def installed_version(program: str) -> str | None:
    """``<cli> --version``; None when it fails (a wrapper such as mise may
    print something else then)."""
    try:
        code, text = _run([program, '--version'], VERSION_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_version(text) if code == 0 else None


# --- who installed it -----------------------------------------------------------

@dataclass
class Install:
    method: str
    """npm, pnpm, bun, yarn, volta, brew, native, agy, or a manual-only one:
    nix, winget, choco, scoop, mise, macports, unknown."""
    command: list[str] | None = None
    """The update command Cognitrix runs; None: manual only."""
    manual: str = ''
    """The same command written out, to run by hand."""
    env: dict[str, str] = field(default_factory=dict)
    package: str = ''
    latest_from: str = 'npm'
    """npm, claude, codex, agy or '' (no way to tell)."""


def _norm(path: str) -> str:
    return path.replace('\\', '/').lower()


def _npm_prefix(key: str, package: str, path: str, real: str) -> str | None:
    """The npm prefix a global install of ``package`` lives under, else None."""
    shim_dir = os.path.dirname(path)
    if Path(shim_dir, 'node_modules', *package.split('/'), 'package.json').exists():
        return shim_dir  # Windows: npm's .cmd shims sit beside node_modules
    marker = f'/node_modules/{package.lower()}/'
    index = _norm(real).find(marker)
    if index <= 0:
        return None
    root = real[:index]  # <prefix>/lib or <prefix> (Windows)
    if os.path.basename(root.rstrip('/\\')).lower() == 'lib':
        return os.path.dirname(root.rstrip('/\\'))
    return root


def _which(name: str) -> str | None:
    from cognitrix.common.shell import child_env

    return shutil.which(name, path=child_env().get('PATH'))


def detect(key: str, path: str, version: str | None = None) -> Install:
    """Who installed the CLI at ``path`` and how to update it."""
    real = os.path.realpath(path)
    both = f'{_norm(path)}|{_norm(real)}'
    program = path
    package = NPM_PACKAGES.get(key, '')
    if key == 'opencode' and version_key(version)[:1] >= (2,):
        package = OPENCODE_2_PACKAGE
    brew = BREW_NAMES.get(key, key)

    if '/nix/store/' in both:
        return Install('nix', manual='Update it in your Nix configuration.', package=package)
    if '/winget/' in both or '/microsoft/winget' in both:
        return Install('winget', manual=f'winget upgrade {brew}', package=package)
    if '/chocolatey/' in both:
        return Install('choco', manual=f'choco upgrade {brew}', package=package)
    if '/scoop/' in both:
        return Install('scoop', manual=f'scoop update {brew}', package=package)
    if '/mise/' in both:
        tool = {'claude-code': 'claude', 'codex': 'codex'}.get(key, package or key)
        return Install('mise', manual=f'mise upgrade {tool}', package=package)

    # The CLI's own installer.
    if key == 'claude-code' and ('/.local/share/claude/' in both or '/claude/versions/' in both
                                 or _norm(path).endswith('/.local/bin/claude.exe')):
        return Install('native', [program, 'update'], 'claude update', latest_from='claude', package=package)
    if key == 'codex':
        match = re.search(r'^(.*)/packages/standalone/', real.replace('\\', '/'), re.IGNORECASE)
        if match:
            return Install('native', [program, 'update'], 'codex update',
                           env={'CODEX_HOME': match.group(1)}, latest_from='codex', package=package)
    if key == 'opencode' and '/.opencode/bin/' in both:
        return Install('native', [program, 'upgrade', '--method', 'curl'], 'opencode upgrade', package=package)
    if key == 'antigravity-cli':
        if '/cellar/' in both or '/caskroom/' in both:
            return Install('brew', manual=f'brew upgrade {brew}', latest_from='agy')
        return Install('agy', ['download'], 'agy also updates itself when it runs', latest_from='agy')

    if '/cellar/' in both or '/caskroom/' in both:
        match = re.search(r'/(cellar|caskroom)/([^/]+)/', _norm(real))
        name = match.group(2) if match else brew
        cask = bool(match and match.group(1) == 'caskroom')
        brew_bin = _which('brew')
        argv = ['upgrade', *(['--cask'] if cask else []), name]
        return Install('brew', [brew_bin, *argv] if brew_bin else None, 'brew ' + ' '.join(argv), package=package)
    if not package:
        return Install('unknown', latest_from='')

    target = f'{package}@latest'
    for marker, method, tool, args in (
        ('/.bun/', 'bun', 'bun', ['add', '-g', target]),
        ('/pnpm/', 'pnpm', 'pnpm', ['add', '-g', target]),
        ('/.volta/', 'volta', 'volta', ['install', target]),
        ('/.yarn/', 'yarn', 'yarn', ['global', 'add', target]),
        ('/yarn/global/', 'yarn', 'yarn', ['global', 'add', target]),
    ):
        if marker in both:
            found = _which(tool)
            return Install(method, [found, *args] if found else None, f'{tool} {" ".join(args)}', package=package)

    prefix = _npm_prefix(key, package, path, real)
    if prefix:
        npm = _which('npm')
        args = ['install', '-g', '--prefix', prefix, target]
        return Install('npm', [npm, *args] if npm else None, f'npm install -g {target}', package=package)
    return Install('unknown', manual=f'npm install -g {target}', package=package)


# --- latest versions --------------------------------------------------------------

_latest: dict[str, tuple[str | None, float]] = {}
_latest_lock = threading.Lock()


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={'User-Agent': 'cognitrix', 'Accept': 'application/json, text/plain'})
    with urllib.request.urlopen(request, timeout=LOOKUP_TIMEOUT) as answer:  # noqa: S310 - fixed https URLs
        return answer.read(1 << 20)


def agy_platform() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = 'arm64' if machine in ('arm64', 'aarch64') else 'amd64'
    if system == 'darwin':
        return f'darwin_{arch}'
    if system == 'windows':
        return f'windows_{arch}'
    musl = Path(f'/lib/libc.musl-{"aarch64" if arch == "arm64" else "x86_64"}.so.1').exists()
    return f'linux_{arch}' + ('_musl' if musl else '')


def agy_manifest() -> dict[str, Any]:
    return json.loads(_fetch(AGY_MANIFEST_URL.format(platform=agy_platform())))


def _lookup(source: str, package: str) -> str | None:
    if source == 'npm':
        return parse_version(json.loads(_fetch(NPM_LATEST_URL.format(package=package))).get('version', ''))
    if source == 'claude':
        return parse_version(_fetch(CLAUDE_LATEST_URL).decode('utf-8', 'replace'))
    if source == 'codex':
        return parse_version(str(json.loads(_fetch(CODEX_LATEST_URL)).get('tag_name', '')))
    if source == 'agy':
        return parse_version(str(agy_manifest().get('version', '')))
    return None


def latest_version(source: str, package: str = '', *, fresh: bool = False) -> str | None:
    if not source:
        return None
    cache_key = f'{source}:{package}'
    now = time.time()
    with _latest_lock:
        hit = _latest.get(cache_key)
    if hit and hit[1] > now and not fresh:
        return hit[0]
    try:
        value = _lookup(source, package)
    except Exception as exc:  # offline, blocked, or the format changed
        logger.warning('Could not look up the latest %s version (%s): %s', package or source, source, exc)
        value = None
    with _latest_lock:
        _latest[cache_key] = (value, now + (LATEST_TTL if value else LATEST_FAILED_TTL))
    return value


# --- the update runs --------------------------------------------------------------

@dataclass
class Job:
    key: str
    status: str = 'queued'
    """queued, running, updated, unchanged, failed"""
    started_at: float | None = None
    finished_at: float | None = None
    from_version: str | None = None
    to_version: str | None = None
    output: str = ''
    message: str = ''
    force: bool = False
    """The person chose Update anyway while the CLI was working in a chat."""


_jobs: dict[str, Job] = {}
_job_drains: dict[str, harness_pool.DrainLease] = {}
_queue: deque[str] = deque()
_jobs_lock = threading.Lock()
_worker: threading.Thread | None = None
_probes: dict[str, tuple[dict[str, Any], float]] = {}


def _active_busy_count(program: str | None) -> int:
    """Active CLI runs for ``program``, excluding warm idle and closing pooled processes."""
    if not program:
        return 0
    total = harness.running_count(program)
    idle = harness_pool.pool.idle_count(program)
    closing = harness_pool.pool.closing_count(program)
    active = harness_pool.pool.active_count(program)
    return max(active, max(0, total - idle - closing))


class UpdateRefused(Exception):
    def __init__(self, message: str, *, busy: bool = False):
        super().__init__(message)
        self.message = message
        self.busy = busy


def _tail(text: str) -> str:
    text = text.strip()
    return text if len(text) <= OUTPUT_CHARS else '…' + text[-OUTPUT_CHARS:]


def _download_agy(program: str) -> str:
    """Download the manifest's build, check it and put it where ``program`` is."""
    from urllib.parse import urlparse

    manifest = agy_manifest()
    url, digest = str(manifest.get('url') or ''), str(manifest.get('sha512') or '').lower()
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname not in AGY_DOWNLOAD_HOSTS or not re.fullmatch(r'[0-9a-f]{128}', digest):
        raise RuntimeError('The Antigravity CLI release manifest looks wrong; nothing was changed.')
    request = urllib.request.Request(url, headers={'User-Agent': 'cognitrix'})
    with urllib.request.urlopen(request, timeout=120) as answer:  # noqa: S310 - checked host above
        payload = answer.read(512 << 20)
    if hashlib.sha512(payload).hexdigest() != digest:
        raise RuntimeError("The download didn't match its checksum; nothing was changed.")
    if url.split('?')[0].endswith('.tar.gz'):
        with tarfile.open(fileobj=io.BytesIO(payload), mode='r:gz') as archive:
            member = next((m for m in archive.getmembers()
                           if m.isfile() and os.path.basename(m.name) in ('antigravity', 'agy')), None)
            if member is None:
                raise RuntimeError('The download had no agy program in it; nothing was changed.')
            extracted = archive.extractfile(member)
            payload = extracted.read() if extracted else b''
    target = Path(os.path.realpath(program))
    fd, staged = tempfile.mkstemp(prefix='.agy-update-', dir=target.parent)
    with os.fdopen(fd, 'wb') as out:
        out.write(payload)
    os.chmod(staged, 0o755)
    if os.name == 'nt':
        # A running .exe can be renamed but not overwritten.
        old = target.with_suffix(target.suffix + '.old')
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass
        if target.exists():
            os.replace(target, old)
    os.replace(staged, target)
    return f"Downloaded Antigravity CLI {manifest.get('version')} and checked its SHA-512.\nInstalled at {target}."


def _run_job(job: Job) -> None:
    program = harness.find_program(job.key)
    if not program:
        job.status, job.message = 'failed', f'{harness.HARNESSES[job.key].label} is no longer installed.'
        return
    with harness_pool.pool.begin_drain(job.key, program):
        # It may have started work in a chat while this update waited its turn.
        # Idle pooled processes were drained above so only active turns count.
        busy = _active_busy_count(program)
        if busy and not job.force:
            job.status = 'failed'
            job.message = (f'{harness.HARNESSES[job.key].label} started working in a chat while this update waited, '
                           'so it was left alone. Update again after it finishes, or anyway.')
            return
        job.from_version = installed_version(program)
        install = detect(job.key, program, job.from_version)
        if not install.command:
            job.status, job.message = 'failed', 'Cognitrix can’t update this install; run the command shown.'
            return
        try:
            if install.method == 'agy':
                job.output = _download_agy(program)
            else:
                code, text = _run(install.command, UPDATE_TIMEOUT, install.env)
                job.output = _tail(text)
                if code != 0:
                    job.status, job.message = 'failed', f'The update command stopped with code {code}.'
                    return
        except subprocess.TimeoutExpired:
            job.status, job.message = 'failed', 'The update took longer than 30 minutes and was stopped.'
            return
        except Exception as exc:
            job.status, job.message = 'failed', str(exc) or exc.__class__.__name__
            return
        job.to_version = installed_version(harness.find_program(job.key) or program)
        if job.to_version and job.from_version and version_key(job.to_version) > version_key(job.from_version):
            job.status = 'updated'
        elif job.to_version:
            job.status = 'unchanged'
            job.message = 'Already on the newest version its installer offers.'
        else:
            job.status, job.message = 'failed', 'The update ran, but the CLI no longer starts. See the output.'


def _work() -> None:
    global _worker
    while True:
        with _jobs_lock:
            if not _queue:
                _worker = None
                return
            job_key = _queue.popleft()
            job = _jobs[job_key]
            queued_lease = _job_drains.pop(job_key, None)
            job.status, job.started_at = 'running', time.time()
        try:
            _run_job(job)
        except Exception:
            logger.warning('Updating %s failed', job.key, exc_info=True)
            job.status, job.message = 'failed', 'Something went wrong while updating.'
        finally:
            if queued_lease is not None:
                queued_lease.end()
        job.finished_at = time.time()
        _probes.pop(job.key, None)
        if job.status == 'failed':
            logger.warning('Updating %s failed: %s %s', job.key, job.message, job.output[-500:])


def start_update(key: str, *, force: bool = False) -> Job:
    """Queue an update of one CLI on this computer (one runs at a time)."""
    if key not in harness.HARNESSES:
        raise UpdateRefused('Unknown coding agent CLI.')
    label = harness.HARNESSES[key].label
    program = harness.find_program(key)
    if not program:
        raise UpdateRefused(f'{label} is not installed on this computer.')
    lease = harness_pool.pool.begin_drain(key, program)
    handed_off = False
    try:
        busy = _active_busy_count(program)
        if busy and not force:
            raise UpdateRefused(
                f'{label} is working in {busy} chat{"s" if busy != 1 else ""} right now. Updating it can stop '
                'that work (and on Windows the files in use can’t be replaced). Update after it finishes, or anyway.',
                busy=True)
        global _worker
        old_lease: harness_pool.DrainLease | None = None
        with _jobs_lock:
            current = _jobs.get(key)
            if current and current.status in ('queued', 'running'):
                return current
            if _worker is None:
                thread = threading.Thread(target=_work, name='cli-updates', daemon=True)
                thread.start()
                _worker = thread
            job = _jobs[key] = Job(key, force=force)
            old_lease = _job_drains.pop(key, None)
            _job_drains[key] = lease
            _queue.append(key)
            handed_off = True
        if old_lease is not None:
            old_lease.end()
        return job
    finally:
        if not handed_off:
            lease.end()


def get_job(key: str) -> Job | None:
    return _jobs.get(key)


# --- the page's view ------------------------------------------------------------------

def _probe(key: str, fresh: bool) -> dict[str, Any]:
    hit = _probes.get(key)
    if hit and hit[1] > time.time() and not fresh:
        return hit[0]
    item = harness.HARNESSES[key]
    program = harness.find_program(key)
    view: dict[str, Any] = {'key': key, 'label': item.label, 'installed': bool(program), 'path': program,
                            'version': None, 'method': None, 'can_update': False, 'manual': '',
                            'latest': None}
    if program:
        version = installed_version(program)
        install = detect(key, program, version)
        view.update(version=version, method=install.method, can_update=bool(install.command),
                    manual=install.manual)
        view['latest'] = latest_version(install.latest_from, install.package, fresh=fresh)
    else:
        view['latest'] = latest_version('agy' if key == 'antigravity-cli' else 'npm', NPM_PACKAGES.get(key, ''), fresh=fresh)
    _probes[key] = (view, time.time() + PROBE_TTL)
    return view


def status(*, fresh: bool = False) -> dict[str, Any]:
    """Every CLI: installed version, latest, how it updates, and any update run."""
    from concurrent.futures import ThreadPoolExecutor

    keys = list(harness.HARNESSES)
    with ThreadPoolExecutor(max_workers=len(keys)) as pool:
        views = list(pool.map(lambda k: _probe(k, fresh), keys))
    out = []
    for view in views:
        view = dict(view)
        view['update_available'] = is_behind(view['version'], view['latest'])
        current = _jobs.get(view['key'])
        view['job'] = asdict(current) if current else None
        view['busy'] = _active_busy_count(view['path']) if view['path'] else 0
        out.append(view)
    return {'clis': out, 'checked_at': min((_probes[k][1] - PROBE_TTL for k in keys if k in _probes), default=time.time())}


# --- the sandbox computer's copies ------------------------------------------------

SANDBOX_PROGRAMS = {'claude': 'claude-code', 'codex': 'codex', 'agy': 'antigravity-cli',
                    'copilot': 'copilot-cli', 'opencode': 'opencode'}
SANDBOX_SCRIPT = (
    'for p in ' + ' '.join(SANDBOX_PROGRAMS) + '; do '
    'if command -v "$p" >/dev/null 2>&1; then printf "%s\\t%s\\n" "$p" "$("$p" --version 2>/dev/null | head -n 1)"; fi; '
    'done'
)


def parse_sandbox_versions(text: str) -> dict[str, str | None]:
    found: dict[str, str | None] = {}
    for line in (text or '').splitlines():
        program, _, rest = line.partition('\t')
        key = SANDBOX_PROGRAMS.get(program.strip())
        if key:
            found[key] = parse_version(rest)
    return found


def sandbox_versions(user_key: str) -> dict[str, Any]:
    """The CLIs in the person's sandbox computer, if it is running (never
    starts it). They come with its image: a newer image brings newer CLIs."""
    from cognitrix.computer.sandbox.client import get_manager, sandbox_mode

    if not sandbox_mode():
        return {'enabled': False, 'running': False, 'clis': []}
    mgr = get_manager()
    box = mgr.existing(user_key)
    if box is None:
        return {'enabled': True, 'running': False, 'clis': []}
    code, text, _err = mgr.exec_script(box, SANDBOX_SCRIPT, timeout=60)
    versions = parse_sandbox_versions(text)
    try:
        image_update = bool(mgr.update_available(box))
    except Exception:
        image_update = False
    clis = []
    for key, version in versions.items():
        latest = latest_version('agy' if key == 'antigravity-cli' else 'npm', NPM_PACKAGES.get(key, ''))
        clis.append({'key': key, 'label': harness.HARNESSES[key].label, 'version': version, 'latest': latest,
                     'update_available': is_behind(version, latest)})
    return {'enabled': True, 'running': True, 'image_update': image_update, 'clis': clis}
