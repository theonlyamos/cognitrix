"""Entry point for the engine bundled inside the desktop app.

The desktop shell (Tauri, see ``desktop/``) ships this module frozen with
PyInstaller as one executable, ``cognitrix-engine``. That single executable
has two jobs, picked by its first argument:

    cognitrix-engine engine --port 48210 --parent-pid 1234
        Runs the FastAPI server (API + the built React UI) on 127.0.0.1.

    cognitrix-engine worker --pool=solo ...
        Runs the Celery task worker. The engine starts this itself through
        ``celery_worker.ensure_local_worker`` when a task run is queued; a
        frozen app has no ``python -m celery`` to call, so it re-runs its own
        executable with ``worker`` instead.

    cognitrix-engine pair ADDRESS CODE
        Joins the person's device group: the same as ``cognitrix pair`` from
        the Python package (cognitrix/devices/cli.py). It needs no screen, so a
        cloud VM can install the desktop app's .deb or .rpm (or the engine alone,
        cognitrix-engine-<version>-linux-<arch>.tar.gz, for servers that
        shouldn't install the desktop libraries), pair, then run
        ``cognitrix-engine engine --host <its tailnet address>`` as a service
        (never 0.0.0.0 on a machine the internet can reach: the engine runs
        commands on its host for whoever signs in).

    cognitrix-engine update [--check | --auto on]
        Updates a server's engine (the download in /opt/cognitrix-engine, or
        the .deb/.rpm) to the newest release, checks the download and restarts
        its systemd service; ``--auto on`` does that daily (cognitrix/self_update.py).
        The desktop app updates itself instead.

    cognitrix-engine acp [--agent NAME]
        Runs the Agent Client Protocol server on stdin/stdout, so a code editor
        (Zed, JetBrains, ...) can chat with the app's agents. Same agents,
        keys and chats as the app (cognitrix/acp).

It also works unfrozen: ``python -m cognitrix.desktop engine --port 8000``.
"""
from __future__ import annotations

import argparse
import logging
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from cognitrix.app_settings import get as app_setting
from cognitrix.common.encoding import strip_pyinstaller_env

logger = logging.getLogger('cognitrix.desktop')

DEFAULT_PORT = 48210


def is_frozen() -> bool:
    return bool(getattr(sys, 'frozen', False))


def default_working_folder() -> Path:
    """Where the shell tool and file tools may work when the user hasn't picked
    a folder. A frozen app's cwd is the install dir (or System32 when started
    by Windows at sign-in), which is never what anyone wants."""
    return Path.home() / 'Cognitrix'


DESKTOP_SESSION_MINUTES = 60 * 24 * 30
_LOGIN_SHELL_PATH_TIMEOUT = 2.5
_UNIX_USER_BIN_DIRS = ('.local/bin', '.npm-global/bin', '.bun/bin', '.antigravity/bin')
_UNIX_SYSTEM_BIN_DIRS = ('/opt/homebrew/bin', '/usr/local/bin')
_WINDOWS_USER_BIN_DIRS = ('.local/bin', '.bun/bin', '.antigravity/bin')


def _merge_path_entries(
    sources: list[str],
    *,
    path_sep: str | None = None,
    case_insensitive: bool | None = None,
) -> str:
    """Merge and deduplicate PATH strings while preserving priority order."""
    sep = path_sep or os.pathsep
    fold = (sys.platform == 'win32') if case_insensitive is None else case_insensitive
    seen: set[str] = set()
    merged: list[str] = []
    for source in sources:
        if not source:
            continue
        for raw in source.split(sep):
            entry = raw.strip()
            if not entry:
                continue
            if fold:
                key = entry.rstrip('\\/').lower()
            else:
                key = '/' if entry == '/' else entry.rstrip('/')
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(entry)
    return sep.join(merged)


_NON_POSIX_SHELLS = frozenset({'csh', 'tcsh', 'nu', 'nushell', 'elvish', 'xonsh', 'pwsh'})


def _login_shell_probe_cmd(shell: str | None = None) -> list[str]:
    """Return a login-shell command that prints colon-separated PATH safely."""
    raw = (os.environ.get('SHELL') if shell is None else shell) or ''
    chosen = raw.strip() or '/bin/sh'
    name = Path(chosen).name.lower()
    if name == 'fish':
        return [chosen, '-lc', 'string join : -- $PATH']
    if name in _NON_POSIX_SHELLS:
        return ['/bin/sh', '-lc', 'printf %s "$PATH"']
    return [chosen, '-lc', 'printf %s "$PATH"']


def _probe_login_shell_path(timeout: float = _LOGIN_SHELL_PATH_TIMEOUT) -> str:
    """Ask the user's login shell for its PATH, with a strict timeout."""
    if sys.platform == 'win32':
        return ''
    argv = _login_shell_probe_cmd()
    try:
        proc = subprocess.run(  # noqa: S603
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=strip_pyinstaller_env(dict(os.environ)),
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return ''
    if proc.returncode != 0 or not proc.stdout:
        return ''
    for line in reversed(proc.stdout.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ''


def _read_windows_registry_paths() -> list[str]:
    """Read HKCU and HKLM PATH entries on Windows, expanding %VAR% tokens."""
    if sys.platform != 'win32':
        return []
    try:
        import winreg
    except ImportError:
        return []
    sources: list[str] = []
    targets = (
        (winreg.HKEY_CURRENT_USER, 'Environment'),
        (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'),
    )
    for root, subkey in targets:
        try:
            with winreg.OpenKey(root, subkey) as key:
                value, _kind = winreg.QueryValueEx(key, 'Path')
                if isinstance(value, str) and value.strip():
                    sources.append(os.path.expandvars(value))
        except OSError:
            continue
    return sources


def _enrich_path() -> str:
    """Enrich os.environ['PATH'] so desktop-launched processes and CLI
    harnesses find node, git, claude, codex, copilot, opencode and agy."""
    inherited = os.environ.get('PATH', '')
    if os.environ.get('COGNITRIX_PATH_ENRICHED', '').strip() == '1':
        return inherited
    home = Path.home()
    sources: list[str] = []
    if sys.platform == 'win32':
        sources.append(inherited)
        sources.extend(_read_windows_registry_paths())
        for rel in _WINDOWS_USER_BIN_DIRS:
            sources.append(str(home / rel))
        appdata = os.environ.get('APPDATA', '').strip()
        if appdata:
            sources.append(str(Path(appdata) / 'npm'))
    else:
        shell_path = _probe_login_shell_path()
        if shell_path:
            sources.append(shell_path)
        sources.append(inherited)
        for rel in _UNIX_USER_BIN_DIRS:
            sources.append(str(home / rel))
        sources.extend(_UNIX_SYSTEM_BIN_DIRS)
    merged = _merge_path_entries(sources)
    if merged:
        os.environ['PATH'] = merged
    return merged


def desktop_session_minutes() -> int:
    """Session length for the desktop app: at least 30 days."""
    try:
        configured = int(app_setting('JWT_ACCESS_TOKEN_EXPIRE_MINUTES', '0'))
    except ValueError:
        configured = 0
    return max(configured, DESKTOP_SESSION_MINUTES)


def _prepare_environment(working_folder: str | None) -> None:
    os.environ['COGNITRIX_DESKTOP'] = '1'
    _enrich_path()
    # Everything else is set in Settings (app_settings); no .env is read.
    # A desktop app shouldn't sign you out every half hour, so the sign-in
    # length set in Settings can only make sessions longer here. The UI also
    # refreshes its token while in use, and sessions still end with "Sign out
    # of all devices" in Settings.
    from cognitrix import app_settings
    app_settings.override('JWT_ACCESS_TOKEN_EXPIRE_MINUTES', str(desktop_session_minutes()))
    folder = working_folder or os.environ.get('COGNITRIX_TOOLS_ROOT')
    if not folder:
        path = default_working_folder()
        path.mkdir(parents=True, exist_ok=True)
        folder = str(path)
    os.environ['COGNITRIX_TOOLS_ROOT'] = folder
    # Start the agent's shell in the working folder too, so relative paths
    # line up with what the Settings screen shows.
    try:
        os.chdir(folder)
    except OSError:
        logger.warning('Could not change into working folder %s', folder)
    _reload_settings()


def _reload_settings() -> None:
    """Importing this module already imported the cognitrix package, which
    built `settings` from the environment as it was then. Re-read it in place
    (everything holds the same object) so the values set above apply. Run this
    before the API modules are imported: some copy settings at import time."""
    from cognitrix.config import settings

    settings.__init__()
    try:
        from cognitrix.common import constants
        constants.JWT_ACCESS_TOKEN_EXPIRE_MINUTES = settings.jwt_access_token_expire_minutes
    except ImportError:
        pass


def _parent_alive(pid: int) -> bool:
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes

        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _shutdown_worker() -> None:
    try:
        from cognitrix.celery_worker import stop_local_worker
        stop_local_worker()
    except Exception:
        logger.exception('Could not stop the task worker')


def _watch_parent(pid: int, interval: float = 2.0, on_exit=_shutdown_worker) -> None:
    """Exit when the parent goes away, even if it crashed and never told us
    to stop. The engine watches the desktop shell (an orphaned engine would
    keep the port busy); the worker watches the engine."""
    def loop():
        while True:
            time.sleep(interval)
            if not _parent_alive(pid):
                logger.warning('Parent process %s is gone; exiting', pid)
                if on_exit is not None:
                    on_exit()
                os._exit(0)

    threading.Thread(target=loop, name='parent-watchdog', daemon=True).start()


def run_engine(args: argparse.Namespace) -> int:
    _prepare_environment(args.working_folder)
    if args.parent_pid:
        _watch_parent(args.parent_pid)
    # The task worker inherits this and exits with the engine (see run_worker).
    os.environ['COGNITRIX_ENGINE_PID'] = str(os.getpid())

    import uvicorn

    from cognitrix.api.main import app

    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    finally:
        _shutdown_worker()
    return 0


def run_worker(worker_args: list[str]) -> int:
    engine_pid = os.environ.get('COGNITRIX_ENGINE_PID', '')
    if engine_pid.isdigit():
        _watch_parent(int(engine_pid), on_exit=None)

    from cognitrix.celery_worker import celery

    celery.worker_main(['worker', *worker_args])
    return 0


def run_acp(args: argparse.Namespace) -> int:
    cwd = os.getcwd()
    _prepare_environment(None)
    # The editor started us in its project folder; stay there.
    try:
        os.chdir(cwd)
    except OSError:
        pass
    import asyncio

    from cognitrix.acp.server import serve

    asyncio.run(serve(agent_name=args.agent or '', user_email=args.user or ''))
    return 0


def run_pair(args: argparse.Namespace) -> int:
    """``cognitrix pair`` from the frozen engine: no desktop environment, no server of its own."""
    import asyncio

    try:
        asyncio.run(args.func(args))
    except KeyboardInterrupt:
        pass
    return 0


# The local-voice extra (offline Whisper dictation), which the desktop build
# installs and bundles. Imported by name in cognitrix/providers/transcription.py,
# so only this check notices if the build leaves it out. Not part of
# warmup.missing_libraries(): a plain `pip install cognitrix` doesn't have it.
DESKTOP_EXTRAS = ('faster_whisper', 'ctranslate2', 'av')


def run_libraries() -> int:
    """Import everything the engine loads on first use; the build's own check."""
    import importlib

    from cognitrix.common import warmup

    missing = warmup.missing_libraries()
    if getattr(sys, 'frozen', False):
        for name in DESKTOP_EXTRAS:
            try:
                importlib.import_module(name)
            except Exception as error:  # noqa: BLE001 - any failure means it can't be used
                missing.append(f'{name}: {type(error).__name__}: {error}')
    for line in missing:
        print(f'Not in this build: {line}', file=sys.stderr)
    if not missing:
        print('Every library loaded on first use is in this build')
    return 1 if missing else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='cognitrix-engine', description=__doc__.splitlines()[0])
    from cognitrix.config import VERSION
    parser.add_argument('--version', action='version', version=VERSION)
    sub = parser.add_subparsers(dest='command', required=True)

    engine = sub.add_parser('engine', help='Run the API server for the desktop app')
    engine.add_argument('--host', default='127.0.0.1')
    engine.add_argument('--port', type=int, default=DEFAULT_PORT)
    engine.add_argument('--parent-pid', type=int, default=None,
                        help='Exit when this process (the desktop shell) exits')
    engine.add_argument('--working-folder', default=None,
                        help='Folder the shell and file tools are limited to')
    engine.add_argument('--log-level', default='info')

    sub.add_parser('worker', help='Run the background task worker', add_help=False)

    # `cognitrix pair`, for a machine with the desktop app but no screen (a cloud VM).
    from cognitrix.devices.cli import add_parser as add_pair_parser
    add_pair_parser(sub)

    # Servers have no desktop updater: `cognitrix-engine update`.
    from cognitrix.self_update import add_parser as add_update_parser
    add_update_parser(sub, engine=True)

    sub.add_parser('libraries', help='Check that this build holds every library the engine loads on first use')

    acp = sub.add_parser('acp', help='Run the Agent Client Protocol server for code editors')
    acp.add_argument('--agent', default='', help='Agent to start with (default Assistant)')
    acp.add_argument('--user', default='', help='Email of the account whose agents to use')
    return parser


def _ensure_std_streams() -> None:
    """A windowed (no-console) frozen build has sys.stdout/stderr = None,
    and uvicorn's log formatter calls isatty() on them. Give them a sink."""
    for name in ('stdout', 'stderr'):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, 'w', encoding='utf-8'))


# Where Linux distributions keep their CA certificates.
SYSTEM_CA_FILES = (
    '/etc/ssl/certs/ca-certificates.crt',  # Debian, Ubuntu, Alpine, Arch
    '/etc/pki/tls/certs/ca-bundle.crt',  # Fedora, RHEL, Rocky, Alma, Amazon Linux
    '/etc/ssl/ca-bundle.pem',  # openSUSE
    '/etc/ssl/cert.pem',
)


def _ensure_ca_bundle() -> None:
    """The engine download for Linux servers is built with a Python whose own
    OpenSSL looks for CA certificates where Debian keeps them. On other
    distributions (RHEL, Fedora, openSUSE) every https call would then fail,
    so point it at the system's bundle, or at certifi's if there is none."""
    if not sys.platform.startswith('linux') or os.environ.get('SSL_CERT_FILE') or os.environ.get('SSL_CERT_DIR'):
        return
    import ssl

    paths = ssl.get_default_verify_paths()
    if (paths.cafile and os.path.isfile(paths.cafile)) or (paths.capath and os.path.isdir(paths.capath)
                                                          and any(Path(paths.capath).glob('*.0'))):
        return
    for candidate in SYSTEM_CA_FILES:
        if os.path.isfile(candidate):
            os.environ['SSL_CERT_FILE'] = candidate
            return
    try:
        import certifi
    except ImportError:
        return
    os.environ['SSL_CERT_FILE'] = certifi.where()


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    _ensure_std_streams()
    if is_frozen():
        _ensure_ca_bundle()
    argv = list(sys.argv[1:] if argv is None else argv)
    # `worker` passes everything after it straight to Celery, flags included.
    if argv and argv[0] == 'worker':
        return run_worker(argv[1:])
    args = build_parser().parse_args(argv)
    if args.command == 'engine':
        return run_engine(args)
    if args.command == 'libraries':
        return run_libraries()
    if args.command == 'acp':
        return run_acp(args)
    if args.command == 'pair':
        return run_pair(args)
    if args.command == 'update':
        args.func(args)  # exits with its own code
    return 2


if __name__ == '__main__':
    sys.exit(main())
