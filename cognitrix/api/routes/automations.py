"""Always-on agent endpoints: notes, webhook triggers, wake-ups, the
Automations list, and agent notifications. The public webhook receiver is
``hooks_api``; everything else needs a signed-in session."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel

from cognitrix.agents.access import can_view
from cognitrix.api.routes.tasks import (
    _require_task_edit,
    _require_task_view,
    _run_authority,
    _run_identity,
    _run_visible,
    _user_key,
    _visible_task,
)
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
from cognitrix.config import API_VERSION
from cognitrix.tasks import Task
from cognitrix.tasks.automation import (
    DISPATCHED,
    EVENT_MAX_BYTES,
    MAX_PENDING_EVENTS,
    NOTES_MAX_CHARS,
    PENDING,
    WAKE_FIELDS,
    AgentNotification,
    TaskTrigger,
    TriggerEvent,
    dispatch_trigger_events,
    public_notification,
    public_trigger,
    token_matches,
    unread_notifications,
    utcnow_str,
)
from cognitrix.tasks.repository import RunRepository
from cognitrix.tasks.run import run_acl_allowed

logger = logging.getLogger('cognitrix.log')

automations_api = APIRouter(dependencies=[Depends(jwt_only)])
hooks_api = APIRouter()

HOOK_PATH = f'/api/{API_VERSION}/hooks/{{trigger_id}}/{{token}}'


# --- notes and wake-ups ---------------------------------------------------------

class NotesBody(BaseModel):
    notes: str | None = None


@automations_api.put('/tasks/{task_id}/notes')
async def save_notes(task_id: str, body: NotesBody, ctx: AuthContext = Depends(get_auth_context)):
    task = await _require_task_edit(await _visible_task(task_id), ctx)
    notes = (body.notes or '').strip()
    if len(notes) > NOTES_MAX_CHARS:
        raise HTTPException(status_code=422, detail=f'Notes must be at most {NOTES_MAX_CHARS} characters')
    await Task.update_one({'id': task.id}, {'notes': notes or None})
    return {'notes': notes or None}


class ReportingBody(BaseModel):
    report_to: str | None = None
    report_only_on: str | None = None


@automations_api.put('/tasks/{task_id}/reporting')
async def save_reporting(task_id: str, body: ReportingBody, ctx: AuthContext = Depends(get_auth_context)):
    """Who hears about a finished run of an agent-created task (tasks/reports.py)."""
    from cognitrix.tasks.reports import effective_report_to, validate_report_fields

    task = await _require_task_edit(await _visible_task(task_id), ctx)
    reason = validate_report_fields(body.report_to, body.report_only_on)
    if reason:
        raise HTTPException(status_code=422, detail=reason)
    if body.report_to in ('creator', 'both') and not task.created_by:
        raise HTTPException(status_code=422, detail='Only a task an agent created can report to that agent')
    await Task.update_one({'id': task.id}, {'report_to': body.report_to, 'report_only_on': body.report_only_on})
    task.report_to, task.report_only_on = body.report_to, body.report_only_on
    return {'report_to': body.report_to, 'report_only_on': body.report_only_on,
            'report_to_effective': effective_report_to(task)}


class ResultArtifactBody(BaseModel):
    result_artifact: str | None = None


@automations_api.put('/tasks/{task_id}/result-artifact')
async def save_result_artifact(task_id: str, body: ResultArtifactBody, ctx: AuthContext = Depends(get_auth_context)):
    """Whether finished runs keep their result as an artifact (artifact_pages/guidance.py)."""
    from cognitrix.artifact_pages.guidance import RESULT_ARTIFACT_MODES

    task = await _require_task_edit(await _visible_task(task_id), ctx)
    mode = None if body.result_artifact in (None, '', 'auto') else body.result_artifact
    if mode not in RESULT_ARTIFACT_MODES:
        raise HTTPException(status_code=422, detail='result_artifact must be auto, always or off')
    await Task.update_one({'id': task.id}, {'result_artifact': mode})
    return {'result_artifact': mode or 'auto'}


class PreCheckBody(BaseModel):
    pre_check_command: str | None = None
    pre_check_timeout: int | None = None


@automations_api.put('/tasks/{task_id}/pre-check')
async def save_pre_check(task_id: str, body: PreCheckBody, ctx: AuthContext = Depends(get_auth_context)):
    """Configure or clear a task's zero-token pre-check command (tasks/scheduler.py)."""
    from cognitrix.tasks.scheduler import normalize_pre_check_command, validate_pre_check_policy

    if ctx.api_key is not None:
        raise HTTPException(
            status_code=403,
            detail='API keys cannot configure pre_check_command. Configure it while signed in.',
        )
    task = await _require_task_edit(await _visible_task(task_id), ctx)
    command = normalize_pre_check_command(body.pre_check_command)
    reason = await validate_pre_check_policy(task, command, body.pre_check_timeout)
    if reason:
        raise HTTPException(status_code=422, detail=reason)
    timeout = body.pre_check_timeout if command is not None else None
    updates: dict[str, Any] = {
        'pre_check_command': command,
        'pre_check_timeout': timeout,
    }
    if command != normalize_pre_check_command(task.pre_check_command):
        updates['pre_check_last_status'] = None
        updates['pre_check_last_skipped_at'] = None
    if task.schedule_enabled:
        requested_by, _actor = _run_identity(ctx)
        authority_kind, authority_id = _run_authority(ctx)
        updates['schedule_requested_by'] = requested_by
        updates['schedule_authority_kind'] = authority_kind
        updates['schedule_authority_id'] = authority_id
    await Task.update_one({'id': task.id}, updates)
    return {
        'pre_check_command': command,
        'pre_check_timeout': timeout,
        'pre_check_last_status': updates.get('pre_check_last_status', task.pre_check_last_status),
        'pre_check_last_skipped_at': updates.get('pre_check_last_skipped_at', task.pre_check_last_skipped_at),
    }


@automations_api.delete('/tasks/{task_id}/wake')
async def cancel_wake(task_id: str, ctx: AuthContext = Depends(get_auth_context)):
    """Cancel a pending agent wake-up (Schedule Next Check)."""
    task = await _require_task_edit(await _visible_task(task_id), ctx)
    cleared: dict[str, Any] = {field: None for field in WAKE_FIELDS}
    cleared['wake_pending'] = False
    await Task.update_one({'id': task.id}, cleared)
    return {'wake_pending': False}


# --- triggers -----------------------------------------------------------------------

class TriggerCreate(BaseModel):
    name: str = ''
    kind: str = 'webhook'
    """"webhook" (a secret URL) or "gmail" (new mail in your connected Gmail)."""
    match: str = ''
    target: str = ''
    """Watch triggers: the page or feed address, or the folder."""
    every_minutes: int | None = None
    lead_minutes: int | None = None
    """Calendar triggers: how long before an event starts."""


class TriggerPatch(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    match: str | None = None
    every_minutes: int | None = None
    lead_minutes: int | None = None


async def _owned_trigger(task_id: str, trigger_id: str, ctx: AuthContext) -> tuple[Task, TaskTrigger]:
    task = await _require_task_edit(await _visible_task(task_id), ctx)
    trigger = await TaskTrigger.get(trigger_id)
    if trigger is None or str(trigger.task_id) != str(task.id):
        raise HTTPException(status_code=404, detail='Trigger not found')
    return task, trigger


def _secret_response(trigger: TaskTrigger, token: str) -> dict[str, Any]:
    return {
        **public_trigger(trigger),
        'token': token,
        'path': HOOK_PATH.format(trigger_id=trigger.id, token=token),
    }


def _trigger_authority(ctx: AuthContext):
    from cognitrix.tasks.trigger_service import TriggerAuthority

    requested_by, _actor = _run_identity(ctx)
    authority_kind, authority_id = _run_authority(ctx)
    return TriggerAuthority(owner=_user_key(ctx), requested_by=requested_by,
                            authority_kind=authority_kind, authority_id=authority_id)


@automations_api.get('/tasks/{task_id}/triggers')
async def list_triggers(task_id: str, ctx: AuthContext = Depends(get_auth_context)):
    from cognitrix.tasks import trigger_service

    task = _require_task_view(await _visible_task(task_id), ctx)
    return [public_trigger(row) for row in await trigger_service.for_task(task)]


@automations_api.post('/tasks/{task_id}/triggers', status_code=201)
async def create_trigger(task_id: str, body: TriggerCreate, ctx: AuthContext = Depends(get_auth_context)):
    """Add a trigger. A webhook's secret URL is returned once, here."""
    from cognitrix.tasks import trigger_service

    task = await _require_task_edit(await _visible_task(task_id), ctx)
    try:
        trigger, token, _note = await trigger_service.create(
            task, _trigger_authority(ctx), kind=body.kind or 'webhook', name=body.name, match=body.match,
            target=body.target, every_minutes=body.every_minutes, lead_minutes=body.lead_minutes)
    except trigger_service.TriggerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _secret_response(trigger, token) if token else public_trigger(trigger)


@automations_api.post('/tasks/{task_id}/triggers/{trigger_id}/rotate')
async def rotate_trigger(task_id: str, trigger_id: str, ctx: AuthContext = Depends(get_auth_context)):
    """Replace the trigger's secret; the old URL stops working at once."""
    from cognitrix.tasks import trigger_service

    _task, trigger = await _owned_trigger(task_id, trigger_id, ctx)
    try:
        token = await trigger_service.rotate(trigger, _trigger_authority(ctx))
    except trigger_service.TriggerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _secret_response(trigger, token)


@automations_api.post('/tasks/{task_id}/triggers/{trigger_id}/reveal')
async def reveal_trigger_url(task_id: str, trigger_id: str, ctx: AuthContext = Depends(get_auth_context)):
    """The URL of a webhook an agent made, shown to the task's owner once."""
    from cognitrix.tasks import trigger_service

    _task, trigger = await _owned_trigger(task_id, trigger_id, ctx)
    try:
        token = await trigger_service.reveal(trigger)
    except trigger_service.TriggerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _secret_response(trigger, token)


@automations_api.patch('/tasks/{task_id}/triggers/{trigger_id}')
async def update_trigger(task_id: str, trigger_id: str, body: TriggerPatch,
                         ctx: AuthContext = Depends(get_auth_context)):
    from cognitrix.tasks import trigger_service

    _task, trigger = await _owned_trigger(task_id, trigger_id, ctx)
    try:
        trigger, _token = await trigger_service.update(
            trigger, _trigger_authority(ctx), name=body.name, enabled=body.enabled, match=body.match,
            every_minutes=body.every_minutes, lead_minutes=body.lead_minutes)
    except trigger_service.TriggerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return public_trigger(trigger)


@automations_api.delete('/tasks/{task_id}/triggers/{trigger_id}')
async def delete_trigger(task_id: str, trigger_id: str, ctx: AuthContext = Depends(get_auth_context)):
    from cognitrix.tasks import trigger_service

    _task, trigger = await _owned_trigger(task_id, trigger_id, ctx)
    await trigger_service.delete(trigger)
    return {'deleted': True}


# --- public webhook receiver -----------------------------------------------------

async def _dispatch_soon() -> None:
    try:
        await dispatch_trigger_events()
    except Exception:
        logger.exception('Immediate webhook dispatch failed; the scheduler will retry')


@hooks_api.post('/hooks/{trigger_id}/{token}', status_code=202)
async def receive_hook(trigger_id: str, token: str, request: Request, background_tasks: BackgroundTasks):
    """Anyone holding the secret URL may queue one run of the task."""
    trigger = await TaskTrigger.get(trigger_id)
    # One answer for unknown, wrong-secret and disabled, so the URL can't be probed.
    from cognitrix.tasks.trigger_service import authority_here

    if (trigger is None or trigger.kind != 'webhook' or not token_matches(trigger, token)
            or not trigger.enabled or not authority_here(trigger)):
        raise HTTPException(status_code=404, detail='Not Found')
    task = await _visible_task(trigger.task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='Not Found')

    declared = request.headers.get('content-length')
    if declared and declared.isdigit() and int(declared) > EVENT_MAX_BYTES:
        raise HTTPException(status_code=413, detail=f'Payload must be at most {EVENT_MAX_BYTES} bytes')
    body = b''
    async for chunk in request.stream():
        body += chunk
        if len(body) > EVENT_MAX_BYTES:
            raise HTTPException(status_code=413, detail=f'Payload must be at most {EVENT_MAX_BYTES} bytes')

    pending = await TriggerEvent.find({'task_id': trigger.task_id, 'status': PENDING}) or []
    if len(pending) >= MAX_PENDING_EVENTS:
        raise HTTPException(status_code=429, detail='Too many events are waiting for this task')

    event = TriggerEvent(
        trigger_id=str(trigger.id),
        task_id=str(trigger.task_id),
        payload=body.decode('utf-8', errors='replace'),
        content_type=(request.headers.get('content-type') or '')[:100],
        received_at=utcnow_str(),
    )
    await event.save()
    background_tasks.add_task(_dispatch_soon)
    return {'event_id': event.id, 'status': 'queued'}


# --- automations list ---------------------------------------------------------------

def _is_automation(task: Task, trigger_count: int) -> bool:
    return bool(task.schedule_enabled or task.wake_pending or task.notes or trigger_count
                or task.schedule_at or task.schedule_interval or task.schedule_cron
                or task.pre_check_command)


async def _automation_summary(task: Task, triggers: list[TaskTrigger], ctx: AuthContext) -> dict[str, Any]:
    from cognitrix.api.routes import tasks as _task_routes
    from cognitrix.devices import homes
    from cognitrix.tasks.run import format_run_timestamp, run_utc_timestamp

    raw_latest = await RunRepository().latest_run(task.id)
    latest = raw_latest
    # Same rule as the run endpoints: on a shared task you only see runs you may open.
    if latest is not None and not (run_acl_allowed(latest, ctx) and await _run_visible(task, latest, ctx)):
        latest = None
    last_run = None
    if latest is not None:
        status = getattr(latest.status, 'value', latest.status)
        last_run = {
            'id': latest.id,
            'status': status,
            'trigger_kind': latest.trigger_kind,
            'completed_at': latest.completed_at,
            'result': (latest.result or '')[:300],
        }
    hidden_local = raw_latest is not None and latest is None
    if hidden_local:
        allow_synced = False
    elif getattr(task, 'owner_id', None) is not None:
        allow_synced = True
    else:
        allow_synced = await _task_routes.is_admin(getattr(ctx, 'user', None))
    synced_status = str(getattr(task, 'last_run_status', None) or '').strip().lower()
    synced_at = format_run_timestamp(getattr(task, 'last_run_at', None))
    synced_device = str(getattr(task, 'last_run_device', None) or '').strip()
    local_device = homes.current_device_id(getattr(task, 'owner_id', None))
    same_local_device = latest is not None and bool(local_device and synced_device == local_device)
    if allow_synced and not same_local_device and synced_status in ('completed', 'failed', 'cancelled') and synced_at:
        active = latest is not None and getattr(latest.status, 'value', latest.status) in ('queued', 'running', 'cancelling')
        local_at = run_utc_timestamp(latest) if latest is not None else None
        if not active and (local_at is None or synced_at > local_at):
            last_run = {
                'id': None,
                'status': synced_status,
                'trigger_kind': None,
                'completed_at': synced_at,
                'result': '',
            }
    pending_events = await TriggerEvent.find({'task_id': task.id, 'status': PENDING}) or []
    return {
        'id': task.id,
        'title': task.title,
        'schedule_at': task.schedule_at,
        'schedule_interval': task.schedule_interval,
        'schedule_cron': task.schedule_cron,
        'schedule_enabled': bool(task.schedule_enabled),
        'next_run_at': task.next_run_at,
        'pre_check_command': task.pre_check_command,
        'pre_check_timeout': task.pre_check_timeout,
        'pre_check_last_skipped_at': task.pre_check_last_skipped_at,
        'pre_check_last_status': task.pre_check_last_status,
        'wake_pending': bool(task.wake_pending),
        'wake_at': task.wake_at,
        'wake_reason': task.wake_reason,
        'notes': (task.notes or '')[:300],
        'triggers': [public_trigger(row) for row in triggers],
        'pending_events': len(pending_events),
        'last_run': last_run,
    }


@automations_api.get('/automations')
async def list_automations(ctx: AuthContext = Depends(get_auth_context)):
    user_key = _user_key(ctx)
    by_task: dict[str, list[TaskTrigger]] = {}
    for row in await TaskTrigger.find({}) or []:
        by_task.setdefault(str(row.task_id), []).append(row)
    tasks = [
        task for task in await Task.all() or []
        if not task.deleted_at and can_view(task, user_key)
        and _is_automation(task, len(by_task.get(str(task.id), [])))
    ]
    return await asyncio.gather(*[
        _automation_summary(task, by_task.get(str(task.id), []), ctx) for task in tasks
    ])


@automations_api.get('/tasks/{task_id}/events')
async def list_trigger_events(task_id: str, ctx: AuthContext = Depends(get_auth_context)):
    """Recent webhook deliveries for a task, newest first (payloads trimmed)."""
    task = _require_task_view(await _visible_task(task_id), ctx)
    rows = await TriggerEvent.find({'task_id': task.id}) or []
    rows.sort(key=lambda row: row.received_at or '', reverse=True)
    return [{
        'id': row.id,
        'trigger_id': row.trigger_id,
        'status': row.status,
        'received_at': row.received_at,
        'run_id': row.run_id if row.status == DISPATCHED else None,
        'payload': (row.payload or '')[:500],
        'error': row.error,
    } for row in rows[:20]]


# --- notifications ------------------------------------------------------------------

@automations_api.get('/notifications')
async def list_notifications(ctx: AuthContext = Depends(get_auth_context)):
    rows = await unread_notifications(_user_key(ctx))
    rows.sort(key=lambda row: str(row.json().get('created_at') or ''), reverse=True)
    return [public_notification(row) for row in rows]


@automations_api.post('/notifications/{notification_id}/read')
async def read_notification(notification_id: str, ctx: AuthContext = Depends(get_auth_context)):
    from cognitrix.assistant.inbox import InboxError, dismiss_alert

    try:
        await dismiss_alert(str(_user_key(ctx)), notification_id)
    except InboxError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    return {'read': True}


@automations_api.post('/notifications/read-all')
async def read_all_notifications(ctx: AuthContext = Depends(get_auth_context)):
    rows = await unread_notifications(_user_key(ctx))
    now = utcnow_str()
    for row in rows:
        await AgentNotification.update_one({'id': row.id}, {'read_at': now})
    return {'read': len(rows)}
