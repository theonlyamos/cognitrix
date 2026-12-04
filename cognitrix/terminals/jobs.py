"""Commands agents run in the background, as read-only live tabs.

- On this computer: Bash with ``run_in_background`` and the Coding Agent tool
  (cognitrix/common/shell.py), tagged with the chat that started them.
- In the sandbox: the agent's background jobs there (only when its computer
  is already running; looking never starts one).

A tab's key says where the job is: ``local:<shell id>`` or
``sandbox:<desktop>:<job id>``. A person can watch one and stop it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from cognitrix.terminals.manager import TerminalError

logger = logging.getLogger('cognitrix.terminals')

# Finished jobs stay listed this long, so the end of a run can still be read.
RECENT_S = 15 * 60
LOCAL_POLL_S = 0.3
SANDBOX_POLL_S = 1.5


def _shell_owner(user: Any) -> str:
    # The same owner the Bash tool files background commands under.
    return str(getattr(user, 'id', '') or 'local')


def _agent_names(agents: dict[str, str], agent_id: str) -> str:
    return agents.get(str(agent_id or ''), '') or 'Agent'


def local_jobs(user: Any, chat: str, agents: dict[str, str]) -> list[dict[str, Any]]:
    from cognitrix.common import shell as sh
    out = []
    now = time.time()
    for shell in sh.list_background(_shell_owner(user)):
        if not chat or shell.session_id != chat:
            continue
        running = shell.proc.poll() is None
        if not running and now - shell.started > RECENT_S + 3600:
            continue
        out.append({'key': f'local:{shell.id}', 'title': shell.command.splitlines()[0][:120] if shell.command else shell.id,
                    'agent': _agent_names(agents, shell.agent_id), 'running': running, 'status': shell.status(),
                    'started': shell.started, 'cwd': str(shell.cwd or ''), 'place': 'this_pc'})
    return out


def _sandbox_work(session: Any, desktop: str):
    from cognitrix.common import sandbox_work as sw
    from cognitrix.computer.sandbox.client import get_manager, sandbox_mode
    if not sandbox_mode() or session is None:
        return None
    box = get_manager().existing(session.user_id)
    if box is None:
        return None
    ws = sw.SandboxWork(session.user_id, session.agent_id, box=box, quiet=True)
    ws.agent = desktop
    return ws


def sandbox_jobs(session: Any, desktop: str, agent_name: str) -> list[dict[str, Any]]:
    try:
        ws = _sandbox_work(session, desktop)
        if ws is None:
            return []
        jobs = ws.jobs()
    except Exception:
        logger.debug('Could not list sandbox jobs', exc_info=True)
        return []
    now = time.time()
    out = []
    for job in jobs:
        running = bool(job.get('running'))
        started = float(job.get('started') or now)
        ended = started + float(job.get('seconds') or 0)
        if not running and now - ended > RECENT_S:
            continue
        code = job.get('exit_code')
        status = 'running' if running else (f"stopped ({job['killed']})" if job.get('killed')
                                             else f'exited with code {code}')
        out.append({'key': f"sandbox:{desktop}:{job.get('id')}", 'title': str(job.get('command') or '')[:120],
                    'agent': agent_name, 'running': running, 'status': status, 'started': started,
                    'cwd': str(job.get('cwd') or ''), 'place': 'sandbox'})
    return out


def parse_key(key: str) -> tuple[str, str, str]:
    """('local', '', shell id) or ('sandbox', desktop, job id)."""
    parts = str(key or '').split(':')
    if len(parts) == 2 and parts[0] == 'local' and parts[1]:
        return 'local', '', parts[1]
    if len(parts) == 3 and parts[0] == 'sandbox' and parts[1] and parts[2]:
        return 'sandbox', parts[1], parts[2]
    raise TerminalError('No such command.', 404)


def stop(user: Any, session: Any, key: str) -> None:
    from cognitrix.common import shell as sh
    where, desktop, job_id = parse_key(key)
    if where == 'local':
        shell = sh.get_background(job_id, _shell_owner(user))
        if shell is None:
            raise TerminalError('No such command.', 404)
        sh.stop_background(shell)
        return
    ws = _sandbox_work(session, desktop)
    if ws is None:
        raise TerminalError("The sandbox isn't running.", 409)
    try:
        ws.stop_job(job_id)
    except Exception as exc:
        raise TerminalError(f"Couldn't stop it: {exc}", 409) from None


async def stream(user: Any, session: Any, key: str, send, stopped: asyncio.Event) -> None:
    """Send a job's output with ``send(kind, value)`` until it ends or ``stopped`` is set."""
    from cognitrix.common import shell as sh
    from cognitrix.common.encoding import decode_output
    where, desktop, job_id = parse_key(key)
    if where == 'local':
        shell = sh.get_background(job_id, _shell_owner(user))
        if shell is None:
            raise TerminalError('No such command.', 404)
        offset = 0
        while not stopped.is_set():
            data, offset_after = sh.peek_background(shell, offset)
            if data:
                await send('data', decode_output(data))
            offset = offset_after
            if shell.proc.poll() is not None:
                data, offset = sh.peek_background(shell, offset)
                if data:
                    await send('data', decode_output(data))
                await send('exit', shell.proc.poll())
                return
            try:
                await asyncio.wait_for(stopped.wait(), LOCAL_POLL_S)
            except TimeoutError:
                pass
        return

    ws = await asyncio.to_thread(_sandbox_work, session, desktop)
    if ws is None:
        raise TerminalError("The sandbox isn't running.", 409)
    shown = ''
    while not stopped.is_set():
        try:
            text = await asyncio.to_thread(ws.full_output, job_id)
            jobs = await asyncio.to_thread(ws.jobs)
        except Exception as exc:
            await send('data', f'\r\n[Lost the sandbox: {exc}]\r\n')
            await send('exit', None)
            return
        if text != shown:
            if shown and text.startswith(shown):
                await send('data', text[len(shown):])
            else:
                await send('data', ('\x1b[2J\x1b[H' if shown else '') + text)
            shown = text
        job = next((j for j in jobs if str(j.get('id')) == job_id), None)
        if job is None or not job.get('running'):
            await send('exit', (job or {}).get('exit_code'))
            return
        try:
            await asyncio.wait_for(stopped.wait(), SANDBOX_POLL_S)
        except TimeoutError:
            pass
