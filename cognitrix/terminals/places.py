"""Where a chat's terminal can run, and starting one there.

- This PC: only in the desktop app, and only from the app's own window on
  that PC: the request comes over loopback on the direct door, and carries
  the token the app started the engine with (a browser signed in on the same
  PC, or a session over the tailnet or the network, gets no shell). A shared web server never offers its own shell.
- The sandbox: the person's sandboxed computer (Docker), as the computer's
  own user, starting in the agent's folder there.
- A paired PC: one of the person's PCs with Terminal switched on there.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cognitrix.terminals import SANDBOX, THIS_PC
from cognitrix.terminals.manager import Terminal, TerminalError, manager
from cognitrix.terminals.pc import PcBackend, is_pc_place, open_on_pc, pc_id, pc_place

logger = logging.getLogger('cognitrix.terminals')

SANDBOX_HOME = '/home/agent'
SANDBOX_WORK = '/home/agent/work'


DESKTOP_TOKEN_HEADER = 'X-Cognitrix-Desktop-Token'


@dataclass
class DraftChat:
    """A new chat that has no record yet: where it will work, as the message
    box has it set (its computer, folders, sandbox switch and project). Its
    terminals are filed under ``key`` until the chat is saved (``adopt``)."""

    key: str
    user_id: str = ''
    agent_id: str = ''
    folders: list[dict[str, Any]] | None = None
    computer: str = ''
    run_in_sandbox: bool | None = None
    project_id: str = ''
    task_id: str = ''
    id: str = ''

    @property
    def chat(self) -> str:
        return f'draft:{self.key}'

    def scratch_path(self) -> str:
        raise ValueError('A draft has no scratch folder yet.')


def desktop_app() -> bool:
    return os.environ.get('COGNITRIX_DESKTOP') == '1'


def native_app(request: Any) -> bool:
    """The request carries the token the desktop app started this engine
    with (only the app's own windows can get it; a browser on the same PC can't)."""
    from cognitrix.computer import overlay
    headers = getattr(request, 'headers', None)
    return bool(headers is not None and overlay.token_ok(headers.get(DESKTOP_TOKEN_HEADER)))


def at_this_pc(request: Any) -> bool:
    """The request comes from this PC itself, not over the tailnet or the network."""
    import ipaddress

    from cognitrix import signins
    from cognitrix.tailscale import doors

    if request is None:
        return False
    address = signins.client_address(request)
    try:
        local = ipaddress.ip_address(address).is_loopback
    except ValueError:
        local = address == 'localhost'
    return local and doors.door_of(request) == doors.DIRECT


def this_pc_allowed(request: Any, native: bool | None = None) -> tuple[bool, str]:
    """``native``: already known to come from the desktop app's own window (a
    socket's ticket says so); otherwise the request must carry its token."""
    if not desktop_app():
        return False, "This server doesn't open shells on itself."
    if not at_this_pc(request) or not (native_app(request) if native is None else native):
        return False, 'Only the Cognitrix app on this PC itself can open a terminal on it.'
    return True, ''


# ---------------------------------------------------------------------------
# The chat
# ---------------------------------------------------------------------------

async def chat_folders(session: Any, agent: Any = None) -> list[dict[str, Any]]:
    """The chat's working folders on the person's computer: [{path, name}]."""
    from cognitrix.common.folders import normalize_folders, scratch_path
    source = getattr(session, 'folders', None) if session is not None else None
    if source is None:
        project = None
        if session is not None:
            try:
                from cognitrix.projects.context import for_session
                project = await for_session(session)
            except Exception:
                project = None
        if project is not None and project.folders:
            source = [dict(f) for f in project.folders]
        else:
            source = list(getattr(agent, 'folders', None) or [])
    scratch = None
    if session is not None:
        try:
            scratch = session.scratch_path()
        except Exception:
            scratch = None
    try:
        folders = normalize_folders(source or [], validate=False, scratch=scratch)
    except Exception:
        folders = []
    out = [{'path': f.path, 'name': f.label} for f in folders if Path(f.path).is_dir()]
    if scratch and not out:
        scratch_dir = scratch_path(session.scratch_key())
        if scratch_dir.is_dir():
            out.append({'path': str(scratch_dir), 'name': 'scratch'})
    home = str(Path.home())
    if all(os.path.normcase(f['path']) != os.path.normcase(home) for f in out):
        out.append({'path': home, 'name': 'Home'})
    return out


async def sandbox_identity_for(session: Any, agent_id: Any) -> str:
    """The agent's desktop name in the sandbox (the project's, when it shares one)."""
    from cognitrix.computer.sandbox import desktop_name
    name = agent_id
    if session is not None:
        try:
            from cognitrix.projects.context import for_session
            project = await for_session(session)
            if project is not None and project.shared_sandbox:
                name = project.sandbox_name
        except Exception:
            pass
    return desktop_name(name)


def default_place(session: Any, agent: Any, places: list[dict[str, Any]]) -> str | None:
    """Where the chat works: its PC, else the sandbox when its code runs there, else this PC."""
    usable = {p['id'] for p in places if p.get('available')}
    computer = str(getattr(session, 'computer', '') or '') if session is not None else ''
    if computer and pc_place(computer) in usable:
        return pc_place(computer)
    try:
        from cognitrix.common.sandbox_work import wants_sandbox
        sandbox_first = wants_sandbox(getattr(session, 'run_in_sandbox', None), agent)
    except Exception:
        sandbox_first = False
    order = [SANDBOX, THIS_PC] if sandbox_first else [THIS_PC, SANDBOX]
    for place in order:
        if place in usable:
            return place
    return next((p['id'] for p in places if p.get('available')), None)


async def places_for(user: Any, session: Any, agent: Any, request: Any) -> dict[str, Any]:
    """Every place this chat's terminal could run, with its folders."""
    from cognitrix.computer.paired import TERMINAL
    from cognitrix.computer.paired.store import devices_of, is_browser, view

    places: list[dict[str, Any]] = []
    ok, why = this_pc_allowed(request)
    if desktop_app():
        places.append({'id': THIS_PC, 'kind': 'this_pc', 'label': 'This PC', 'available': ok, 'reason': why,
                       'folders': await chat_folders(session, agent) if ok else []})

    from cognitrix.computer.sandbox.client import sandbox_mode
    mode = sandbox_mode()
    if mode:
        agent_name = str(getattr(agent, 'name', '') or '') or 'Agent'
        desktop = await sandbox_identity_for(session, getattr(agent, 'id', None) or 'main')
        work = f'{SANDBOX_WORK}/{desktop}'
        reason = '' if mode == 'docker' else "Terminals on Fly computers aren't supported yet."
        places.append({'id': SANDBOX, 'kind': 'sandbox', 'label': f"{agent_name}'s sandbox",
                       'available': mode == 'docker', 'reason': reason,
                       'folders': [{'path': work, 'name': desktop}, {'path': SANDBOX_HOME, 'name': 'Home'}]})

    user_id = str(getattr(user, 'id', '') or '')
    for device in await devices_of(user_id) if user_id else []:
        if is_browser(device):
            continue
        info = view(device)
        if info.get('group'):
            continue  # one of the person's own devices lends folders and commands, never a terminal
        reason = ''
        if not info['online']:
            reason = f"{device.name} is offline."
        elif info['paused']:
            reason = f'Agents are paused on {device.name}.'
        elif TERMINAL not in info['powers']:
            reason = f'Terminal is switched off on {device.name}. Switch it on there, in Settings, This PC.'
        folders = [{'path': f['path'], 'name': Path(f['path']).name or f['path']}
                   for f in info['folders'] if f.get('writable', True)]
        if not reason and not folders:
            reason = f'{device.name} shares no read & write folder.'
        places.append({'id': pc_place(device.id), 'kind': 'pc', 'label': device.name, 'available': not reason,
                       'reason': reason, 'folders': folders, 'platform': info.get('platform') or ''})
    return {'places': places, 'default': default_place(session, agent, places)}


# ---------------------------------------------------------------------------
# Starting a terminal
# ---------------------------------------------------------------------------

def _pick_folder(place: dict[str, Any], folder: str | None) -> str:
    folders = place.get('folders') or []
    if folder:
        for f in folders:
            if os.path.normcase(str(f['path'])) == os.path.normcase(str(folder)):
                return str(f['path'])
        # A folder inside one of them is fine too (the person moved there before).
        if place['kind'] == 'this_pc':
            real = os.path.realpath(str(folder))
            for f in folders:
                root = os.path.realpath(str(f['path']))
                if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
                    return real
        elif place['kind'] == 'pc':
            # The PC's own path rules apply, and it checks again against what it shares.
            wanted = os.path.normcase(str(folder))
            for f in folders:
                root = os.path.normcase(str(f['path'])).rstrip('/\\')
                if wanted.startswith(root + '/') or wanted.startswith(root + '\\'):
                    return str(folder)
        raise TerminalError("That folder isn't one of this chat's folders there.", 400)
    if not folders:
        raise TerminalError('There is no folder to start in there.', 409)
    return str(folders[0]['path'])


def _local_backend(term: Terminal, argv: list[str], cwd: str | None, env: dict[str, str], cols: int, rows: int):
    from cognitrix.terminals.pty import LocalPty, PtyError
    try:
        return LocalPty(argv, cwd=cwd, env=env, cols=cols, rows=rows, on_data=term.feed, on_exit=term.ended)
    except PtyError as exc:
        raise TerminalError(str(exc), 409) from None


def sandbox_argv(docker: str, container: str, cwd: str, pidfile: str = '') -> list[str]:
    """A login shell in the person's sandbox as the computer's own user. Files
    it makes stay usable by the agents (group read & write, like theirs).
    ``pidfile``: where the shell writes its process id, to end its session later."""
    note = f"[{cwd} isn't there on the sandbox, so this terminal starts in {SANDBOX_HOME}.]"
    script = (('echo $$ > ' + _sh_quote(pidfile) + '; ' if pidfile else '')
              + f'umask 007; cd {_sh_quote(cwd)} 2>/dev/null || {{ echo {_sh_quote(note)}; cd {SANDBOX_HOME}; }}; '
              'if command -v bash >/dev/null 2>&1; then exec bash -l; else exec sh -l; fi')
    return [docker, 'exec', '-it', '-u', 'agent', '-e', 'TERM=xterm-256color', '-e', 'COLORTERM=truecolor',
            '-e', f'HOME={SANDBOX_HOME}', '-e', 'TERM_PROGRAM=Cognitrix', '-w', SANDBOX_HOME, container,
            'sh', '-c', script]


def _sh_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


async def start(*, owner: str, user: Any, session: Any, agent: Any, request: Any, place_id: str,
                folder: str | None, cols: int, rows: int, chat: str = '') -> Terminal:
    """Start a terminal. ``chat``: the chat it belongs to (a draft's key until
    the draft is saved, see ``adopt``)."""
    slot = manager.reserve(owner)
    try:
        return await _start(owner=owner, user=user, session=session, agent=agent, request=request,
                            place_id=place_id, folder=folder, cols=cols, rows=rows, chat=chat, slot=slot)
    finally:
        manager.release(slot)


async def _start(*, owner: str, user: Any, session: Any, agent: Any, request: Any, place_id: str,
                 folder: str | None, cols: int, rows: int, chat: str, slot: str) -> Terminal:
    from cognitrix import audit

    found = await places_for(user, session, agent, request)
    place = next((p for p in found['places'] if p['id'] == place_id), None)
    if place is None:
        raise TerminalError("A terminal can't run there.", 404)
    if not place.get('available'):
        raise TerminalError(place.get('reason') or "A terminal can't run there right now.", 409)
    cwd = _pick_folder(place, folder)
    chat = (str(getattr(session, 'id', '') or '') if session is not None else '') or chat
    term = Terminal(id=manager.new_id(), owner=owner, chat=chat, place=place_id, place_label=place['label'],
                    title='', cwd=cwd, cols=cols, rows=rows)

    if place_id == THIS_PC:
        from cognitrix.terminals.pty import default_shell, shell_env
        argv, term.title = default_shell()
        term.backend = await asyncio.to_thread(_local_backend, term, argv, cwd, shell_env(), cols, rows)
    elif place_id == SANDBOX:
        await _start_sandbox(term, user, session, agent, cwd, cols, rows)
    elif is_pc_place(place_id):
        device_id = pc_id(place_id)
        # Listed before the PC is asked, so its first output (the prompt) and
        # an early exit have somewhere to go; taken off again if it fails.
        manager.add(term, slot)
        try:
            reply = await open_on_pc(device_id, term.id, cwd, cols, rows)
        except BaseException:
            manager.forget(term.id)
            raise
        term.cwd = str(reply.get('cwd') or cwd)
        term.title = str(reply.get('shell') or 'shell')[:40]
        term.backend = PcBackend(device_id, term.id)
        if term.exited:  # it ended before the backend was in place
            term.backend.close()
    else:  # pragma: no cover - places_for only offers the above
        raise TerminalError("A terminal can't run there.", 404)

    manager.add(term, slot)
    audit.record('settings', f"Opened a terminal on {place['label']} in {term.cwd}",
                 user_id=str(getattr(user, 'id', '') or ''), actor=str(getattr(user, 'email', '') or ''),
                 outcome='ok')
    return term


async def _start_sandbox(term: Terminal, user: Any, session: Any, agent: Any, cwd: str, cols: int, rows: int) -> None:
    from cognitrix.computer import DriverError, Unsupported
    from cognitrix.computer.sandbox.client import get_manager
    from cognitrix.terminals.pty import shell_env
    sandboxes = get_manager()
    docker = getattr(sandboxes, 'docker', None) or shutil.which('docker')
    if not docker:
        raise TerminalError("The sandbox needs Docker, and Docker isn't installed here.", 409)
    user_id = getattr(session, 'user_id', None) or getattr(user, 'id', None)
    try:
        box = await asyncio.to_thread(sandboxes.sandbox, user_id)
    except (DriverError, Unsupported) as exc:
        raise TerminalError(f"The sandbox couldn't start: {exc}", 409) from None
    desktop = await sandbox_identity_for(session, getattr(agent, 'id', None) or 'main')
    term.cwd, note = await asyncio.to_thread(_prepare_sandbox_folder, docker, box, user_id, desktop, cwd)
    if note:
        term.feed(note)
    term.title = 'bash'
    term.backend = await asyncio.to_thread(_sandbox_backend, term, docker, box.name, shell_env(), cols, rows)


def _prepare_sandbox_folder(docker: str, box: Any, user_id: Any, desktop: str, cwd: str) -> tuple[str, str]:
    """Make sure the folder the shell starts in is there (a fresh computer has
    no agent folder until something uses it). Returns the folder the shell
    will really start in, and a note for the person when it isn't ``cwd``."""
    import subprocess

    if cwd == f'{SANDBOX_WORK}/{desktop}':
        # The computer makes an agent's folder itself, owned the way its
        # commands expect.
        try:
            from cognitrix.common import sandbox_work as sw
            ws = sw.SandboxWork(user_id, None, box=box)
            ws.agent = desktop
            ws.where()
        except Exception:
            logger.debug("Couldn't make the agent's folder in the sandbox", exc_info=True)
    try:
        found = subprocess.run([docker, 'exec', '-u', 'agent', box.name, 'test', '-d', cwd],  # noqa: S603
                               capture_output=True, timeout=20)
        there = found.returncode == 0
    except (OSError, subprocess.SubprocessError):
        there = True  # can't tell: the shell itself falls back and says so
    if there:
        return cwd, ''
    return SANDBOX_HOME, f'\x1b[33m[{cwd} isn\'t there on the sandbox, so this terminal starts in {SANDBOX_HOME}.]\x1b[0m\r\n'


class SandboxShell:
    """A shell in the sandbox through ``docker exec``. Ending the exec client
    doesn't end what runs inside the container, so closing (or the shell
    ending) also ends the shell's whole session in there."""

    def __init__(self, term: Terminal, docker: str, container: str, env: dict[str, str], cols: int, rows: int):
        from cognitrix.terminals.pty import LocalPty
        self.docker = docker
        self.container = container
        self.pidfile = f'/tmp/.cognitrix-terminal-{term.id}.pid'
        self._cleaned = False

        def on_exit(code: int | None) -> None:
            self.cleanup()
            term.ended(code)

        self.pty = LocalPty(sandbox_argv(docker, container, term.cwd, self.pidfile), cwd=None, env=env, cols=cols,
                            rows=rows, on_data=term.feed, on_exit=on_exit)

    def write(self, data: str) -> None:
        self.pty.write(data)

    def resize(self, cols: int, rows: int) -> None:
        self.pty.resize(cols, rows)

    def close(self) -> None:
        self.cleanup()
        self.pty.close()

    def cleanup(self) -> None:
        import subprocess
        if self._cleaned:
            return
        self._cleaned = True
        try:
            subprocess.run([self.docker, 'exec', '-u', 'agent', self.container, 'sh', '-c',  # noqa: S603
                            sandbox_cleanup_script(self.pidfile)], capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            logger.debug("Couldn't end a sandbox terminal's commands", exc_info=True)


def sandbox_cleanup_script(pidfile: str) -> str:
    """Ends every process in the terminal's session inside the container."""
    f = _sh_quote(pidfile)
    return (f'p=$(cat {f} 2>/dev/null); rm -f {f}; [ -n "$p" ] || exit 0; '
            'pkill -HUP -s "$p" 2>/dev/null || kill -HUP -- "-$p" 2>/dev/null; sleep 1; '
            'pkill -KILL -s "$p" 2>/dev/null || kill -KILL -- "-$p" 2>/dev/null; exit 0')


def _sandbox_backend(term: Terminal, docker: str, container: str, env: dict[str, str], cols: int, rows: int):
    from cognitrix.terminals.pty import PtyError
    try:
        return SandboxShell(term, docker, container, env, cols, rows)
    except PtyError as exc:
        raise TerminalError(str(exc), 409) from None


def adopt(owner: str, draft: str, chat: str) -> int:
    """A draft chat was saved: its terminals now belong to the saved chat."""
    moved = 0
    for term in manager.list(owner, draft):
        term.chat = chat
        moved += 1
    return moved
