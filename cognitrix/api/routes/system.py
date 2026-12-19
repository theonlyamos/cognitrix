"""Engine status and the cross-run inbox, used by the desktop app's Settings
and Inbox screens (the web UI can use them too)."""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
from cognitrix.session_ownership import principal_key

system_api = APIRouter(dependencies=[Depends(jwt_only)])


@system_api.get('/system/info')
async def system_info(_ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """What the local engine is running on. Signed-in sessions only: it names
    folders on this machine."""
    from cognitrix import celery_worker
    from cognitrix.common import addresses, coding_agents
    from cognitrix.config import settings
    from cognitrix.providers import harness

    return {
        'version': settings.version,
        # Which address to show for what (cognitrix/common/addresses.py).
        'addresses': addresses.view(),
        'desktop': os.environ.get('COGNITRIX_DESKTOP') == '1',
        'data_folder': str(settings.workdir),
        'working_folder': str(settings.tools_root),
        'database': settings.db_type,
        # Coding agent CLIs found on PATH, for the Coding Agent tool.
        'coding_agents': list(coding_agents.installed()),
        # The same CLIs as agent providers (providers/harness.py).
        'harnesses': list(harness.installed()),
        'task_queue': 'filesystem' if celery_worker.USE_FILESYSTEM_BROKER else 'redis',
        'worker_running': celery_worker.local_worker_running()
        if celery_worker.USE_FILESYSTEM_BROKER else None,
        'worker_log': str(celery_worker.WORKER_LOGFILE)
        if celery_worker.USE_FILESYSTEM_BROKER else None,
    }


# --- Coding agent CLIs: versions and updates (providers/harness_updates.py) ---------

def _local_clis_only() -> None:
    from fastapi import HTTPException

    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode

    if signed_in_host_process_mode() == HostProcessMode.DENY:
        raise HTTPException(status_code=403, detail='Coding agent CLIs run only in the desktop app, not on this server.')


@system_api.get('/system/coding-clis')
async def coding_clis(refresh: bool = False, _ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Each coding agent CLI on this computer: installed and latest version,
    how it was installed, and the last update run. ``refresh`` checks again
    instead of using the last check (kept 10 minutes; latest versions an hour)."""
    from starlette.concurrency import run_in_threadpool

    from cognitrix.providers import harness_updates

    _local_clis_only()
    return await run_in_threadpool(harness_updates.status, fresh=refresh)


@system_api.get('/system/coding-clis/sandbox')
async def coding_clis_sandbox(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """The CLIs inside the person's sandbox computer, when it is running. They
    come with its image (POST /computer/sandbox/update brings a newer one)."""
    from starlette.concurrency import run_in_threadpool

    from cognitrix.providers import harness_updates

    owner = str(getattr(ctx.user, 'id', None) or getattr(ctx.user, 'email', 'anon'))
    try:
        return await run_in_threadpool(harness_updates.sandbox_versions, owner)
    except Exception as exc:
        import logging

        logging.getLogger('cognitrix.log').warning("Couldn't read the sandbox computer's CLI versions: %s", exc)
        return {'enabled': True, 'running': False, 'clis': [], 'error': "Couldn't reach the agents' computer."}


class CliUpdateBody(BaseModel):
    force: bool = False
    """Update even while the CLI is working in a chat."""


@system_api.post('/system/coding-clis/{key}/update')
async def update_coding_cli(key: str, body: CliUpdateBody | None = None,
                            _ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Update one CLI with the installer that put it on this computer. Only
    ever started by the person (Settings › Models and keys)."""
    from dataclasses import asdict

    from fastapi import HTTPException

    from cognitrix.providers import harness_updates

    _local_clis_only()
    try:
        job = harness_updates.start_update(key, force=bool(body and body.force))
    except harness_updates.UpdateRefused as exc:
        raise HTTPException(status_code=409 if exc.busy else 400,
                            detail={'message': exc.message, 'busy': exc.busy}) from None
    return {'job': asdict(job)}


@system_api.get('/inbox')
async def inbox(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Everything waiting on the signed-in person: approvals parked by task
    runs (answered with POST /tasks/{task_id}/runs/{run_id}/approvals/{id}),
    approvals from chats that are still waiting (``source: 'chat'``, answered
    with POST /agents/approval) and questions from chats that are still open.
    Agents see the same list with Check Inbox (cognitrix/assistant/inbox.py)."""
    from cognitrix.agents.access import is_admin
    from cognitrix.assistant.inbox import items_for

    user_key = principal_key(ctx.user)
    try:
        # The Inbox is polled while the app is open: it tells the proactive
        # assistant the person is around, and their timezone.
        from cognitrix.assistant.proactivity import touch
        from cognitrix.common.clock import client_timezone

        await touch(user_key, client_timezone.get())
    except Exception:
        pass
    items = await items_for(user_key, admin=await is_admin(ctx.user))
    return {'items': items, 'count': len(items)}


# --- health check (cognitrix/health.py) ------------------------------------------

@system_api.get('/health/checks')
async def health_checks(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Every check that applies to this person, with the last result of each."""
    from cognitrix import health

    return await health.get_status(ctx.user)


class HealthRun(BaseModel):
    only: str | None = None
    """One check's id; empty runs every quick check."""
    full: bool = False
    """Also the checks that do something visible (a test email, starting the sandbox)."""
    nightly: bool | None = None


@system_api.post('/health/run')
async def health_run(body: HealthRun, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix import health

    return await health.run(ctx.user, (body.only or '').strip()[:200] or None, full=body.full)


@system_api.put('/health/nightly')
async def health_nightly(body: HealthRun, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix import health

    health.set_nightly(ctx.user, bool(body.nightly))
    return await health.get_status(ctx.user)
