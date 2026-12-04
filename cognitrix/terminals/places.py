"""Where a chat's terminal can run, and starting one there.

- This PC: only in the desktop app, and only from the app's own window on
  that PC (a session reaching the engine over the tailnet or the local
  network gets no shell). A shared web server never offers its own shell.
- The sandbox: the person's sandboxed computer (Docker), as the computer's
  own user, starting in the agent's folder there.
- A paired PC: one of the person's PCs with commands switched on.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path
from typing import Any

from cognitrix.terminals import SANDBOX, THIS_PC
from cognitrix.terminals.manager import Terminal, TerminalError, manager
from cognitrix.terminals.pc import PcBackend, is_pc_place, open_on_pc, pc_id, pc_place

logger = logging.getLogger('cognitrix.terminals')

SANDBOX_HOME = '/home/agent'
SANDBOX_WORK = '/home/agent/work'


def desktop_app() -> bool:
    return os.environ.get('COGNITRIX_DESKTOP') == '1'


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


def this_pc_allowed(request: Any) -> tuple[bool, str]:
    if not desktop_app():
        return False, "This server doesn't open shells on itself."
    if not at_this_pc(request):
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
    from cognitrix.computer.paired import COMMANDS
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
        reason = ''
        if not info['online']:
            reason = f"{device.name} is offline."
        elif info['paused']:
            reason = f'Agents are paused on {device.name}.'
        elif COMMANDS not in info['powers']:
            reason = f'Commands are switched off on {device.name}.'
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


def sandbox_argv(docker: str, container: str, cwd: str) -> list[str]:
    """A login shell in the person's sandbox as the computer's own user. Files
    it makes stay usable by the agents (group read & write, like theirs)."""
    script = (f'umask 007; cd {_sh_quote(cwd)} 2>/dev/null || cd {SANDBOX_HOME}; '
              'if command -v bash >/dev/null 2>&1; then exec bash -l; else exec sh -l; fi')
    return [docker, 'exec', '-it', '-u', 'agent', '-e', 'TERM=xterm-256color', '-e', 'COLORTERM=truecolor',
            '-e', f'HOME={SANDBOX_HOME}', '-e', 'TERM_PROGRAM=Cognitrix', '-w', SANDBOX_HOME, container,
            'sh', '-c', script]


def _sh_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


async def start(*, owner: str, user: Any, session: Any, agent: Any, request: Any, place_id: str,
                folder: str | None, cols: int, rows: int) -> Terminal:
    from cognitrix import audit

    manager.check_room(owner)
    found = await places_for(user, session, agent, request)
    place = next((p for p in found['places'] if p['id'] == place_id), None)
    if place is None:
        raise TerminalError("A terminal can't run there.", 404)
    if not place.get('available'):
        raise TerminalError(place.get('reason') or "A terminal can't run there right now.", 409)
    cwd = _pick_folder(place, folder)
    chat = str(getattr(session, 'id', '') or '') if session is not None else ''
    term = Terminal(id=manager.new_id(), owner=owner, chat=chat, place=place_id, place_label=place['label'],
                    title='', cwd=cwd, cols=cols, rows=rows)

    if place_id == THIS_PC:
        from cognitrix.terminals.pty import default_shell, shell_env
        argv, term.title = default_shell()
        term.backend = await asyncio.to_thread(_local_backend, term, argv, cwd, shell_env(), cols, rows)
    elif place_id == SANDBOX:
        from cognitrix.computer import DriverError, Unsupported
        from cognitrix.computer.sandbox.client import get_manager
        from cognitrix.terminals.pty import shell_env
        sandboxes = get_manager()
        docker = getattr(sandboxes, 'docker', None) or shutil.which('docker')
        if not docker:
            raise TerminalError("The sandbox needs Docker, and Docker isn't installed here.", 409)
        try:
            box = await asyncio.to_thread(sandboxes.sandbox, getattr(session, 'user_id', None) or getattr(user, 'id', None))
        except (DriverError, Unsupported) as exc:
            raise TerminalError(f"The sandbox couldn't start: {exc}", 409) from None
        term.title = 'bash'
        term.backend = await asyncio.to_thread(_local_backend, term, sandbox_argv(docker, box.name, cwd), None,
                                               shell_env(), cols, rows)
    elif is_pc_place(place_id):
        device_id = pc_id(place_id)
        reply = await open_on_pc(device_id, term.id, cwd, cols, rows)
        term.cwd = str(reply.get('cwd') or cwd)
        term.title = str(reply.get('shell') or 'shell')[:40]
        term.backend = PcBackend(device_id, term.id)
    else:  # pragma: no cover - places_for only offers the above
        raise TerminalError("A terminal can't run there.", 404)

    manager.add(term)
    audit.record('settings', f"Opened a terminal on {place['label']} in {term.cwd}",
                 user_id=str(getattr(user, 'id', '') or ''), actor=str(getattr(user, 'email', '') or ''),
                 outcome='ok')
    return term
