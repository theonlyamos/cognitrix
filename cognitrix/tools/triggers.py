"""Agent tools for a task's triggers: what starts a run besides its schedule.

Add Task Trigger, List Task Triggers, Update Task Trigger and Delete Task
Trigger work like Task > Notes and triggers in the app, through the same rules
(``cognitrix/tasks/trigger_service.py``): the caller must be allowed to change
the task, the trigger keeps the caller's authority, and a webhook's secret URL
is shown once, in the result of the call that made it.

From a chat, name the task. Inside a task run, leaving the task out means the
task being run.
"""
from __future__ import annotations

from typing import Any

from cognitrix.tools.management import (
    ToolAuthorizationError,
    _authorize_agent_ids,
    _manager_key,
    _require_scope,
    _task,
)
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import EntityRef, ToolOutcome, current_execution_context

TRIGGER_TOOL_CATEGORY = 'triggers'
"""Agents that can manage tasks get these on every turn, wherever they are reached
(``with_trigger_tools``, from sessions/base.py), and every agent gets them in a task
run, for the task it is running (tasks/orchestrator.py)."""

TASK_TOOL_NAMES = frozenset({
    'create task', 'update task', 'assign task', 'delete task',
    'list tasks', 'get task', 'start task', 'cancel task run',
})
"""Having any of these means the agent can manage tasks, so it can manage their triggers too."""


def manages_tasks(tools: list[Any]) -> bool:
    return any(str(getattr(t, 'name', '')).strip().lower() in TASK_TOOL_NAMES for t in tools or [])


def with_trigger_tools(agent: Any) -> Any:
    """The agent, with the trigger tools added (as a copy) when it can manage tasks."""
    from cognitrix.tools.base import ToolManager

    tools = list(getattr(agent, 'tools', None) or [])
    if not manages_tasks(tools):
        return agent
    names = {str(getattr(t, 'name', '')).strip().lower() for t in tools}
    extra = [t for t in ToolManager.get_tools_by_category(TRIGGER_TOOL_CATEGORY) if t.name.lower() not in names]
    return agent.model_copy(update={'tools': [*tools, *extra]}) if extra else agent


def _authority():
    from cognitrix.tasks.trigger_service import TriggerAuthority

    ctx = current_execution_context()
    user = _manager_key()
    if user is None:
        return TriggerAuthority(owner=None, requested_by=None, authority_kind='system', authority_id=None)
    return TriggerAuthority(owner=user, requested_by=user,
                            authority_kind='api_key' if ctx.api_key_id else 'jwt',
                            authority_id=ctx.api_key_id or user)


async def _target_task(task_ref: str | None, *, edit: bool = True) -> Any:
    ref = (task_ref or '').strip()
    if not ref:
        ref = current_execution_context().task_id or ''
        if not ref:
            raise ValueError('Name the task (its title or id). Only inside a task run can it be left out.')
    return await _task(ref, edit=edit)


async def _find_trigger(task: Any, ref: str) -> Any:
    from cognitrix.tasks import trigger_service

    ref = (ref or '').strip()
    if not ref:
        raise ValueError('Name the trigger (its id or name); List Task Triggers shows them')
    rows = await trigger_service.for_task(task)
    for row in rows:
        if str(row.id) == ref:
            return row
    named = [row for row in rows if str(row.name or '').casefold() == ref.casefold()]
    if len(named) == 1:
        return named[0]
    if named:
        raise ValueError(f"More than one trigger is called '{ref}'; use its id")
    raise ValueError(f"Trigger '{ref}' was not found on task '{task.title}'")


def hook_url(trigger_id: str, token: str) -> tuple[str, bool]:
    """The full webhook URL, and whether outside services can reach it."""
    from cognitrix.api.routes.automations import HOOK_PATH
    from cognitrix.common import addresses

    path = HOOK_PATH.format(trigger_id=trigger_id, token=token)
    base = (addresses.hooks_url() or '').rstrip('/')
    if base:
        return base + path, True
    people = (addresses.people_url() or '').rstrip('/')
    return (people + path) if people else path, False


def _secret_lines(trigger: Any, token: str) -> list[str]:
    url, reachable = hook_url(str(trigger.id), token)
    lines = [f'Webhook URL (shown only this once; give it to the person or the service that will call it): {url}',
             'POST to it (any JSON or text body, up to 16 KB) to start a run; the body reaches the run as data.']
    if not reachable:
        lines.append('This server has no public address yet, so services on the internet can\'t reach it. '
                     'The person can set one in Settings › Server, or turn on Tailscale Funnel.')
    return lines


def describe(trigger: Any) -> str:
    from cognitrix.tasks.automation import public_trigger

    data = public_trigger(trigger)
    parts = [f"- {data['name']} (id {data['id']}): {data['kind']}, {'on' if data['enabled'] else 'paused'}"]
    if data.get('target'):
        parts.append(f"watches {data['target']}")
    if data.get('match'):
        parts.append(f"only \"{data['match']}\"")
    if data.get('every_minutes'):
        parts.append(f"looks every {data['every_minutes']} min")
    if data.get('lead_minutes'):
        parts.append(f"{data['lead_minutes']} min before the event")
    if data['kind'] == 'webhook' and data.get('token_hint'):
        parts.append(f"URL ends …{data['token_hint']}")
    parts.append(f"started {data['fire_count']} run(s)"
                 + (f", last at {data['last_fired_at']} UTC" if data.get('last_fired_at') else ''))
    if data.get('error'):
        parts.append(f"last problem: {data['error']}")
    return '; '.join(parts)


def _folder_target(target: str) -> str:
    """A folder trigger may only watch a folder this turn can read."""
    from cognitrix.common.folders import resolve_path

    ctx = current_execution_context()
    if ctx.device:
        raise ValueError("Folder triggers watch folders on the Cognitrix server, not on the person's PC.")
    try:
        return str(resolve_path(target))
    except Exception as exc:  # PathEscapesRoot and friends: say why in words
        raise ValueError(str(exc)) from None


async def _ensure_runner(task: Any, parent: Any) -> str | None:
    """A trigger starts runs, so the task needs an agent: the calling agent when none is assigned."""
    if task.assigned_agents:
        return None
    self_id = str(getattr(parent, 'id', '') or '')
    if not self_id:
        return None
    from cognitrix.tasks.base import Task

    _authorize_agent_ids([self_id])
    task.assigned_agents = [self_id]
    await Task.update_one({'id': task.id}, {'assigned_agents': task.assigned_agents})
    return 'The task had no agent, so you were assigned to run it.'


async def add_triggers(task: Any, specs: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Add triggers from create_task's ``triggers``. Returns (result lines, warnings)."""
    from cognitrix.tasks import trigger_service

    lines: list[str] = []
    warnings: list[str] = []
    who = _authority()
    for spec in specs:
        if not isinstance(spec, dict):
            warnings.append('A trigger was skipped: each one must be an object with a "kind".')
            continue
        kind = str(spec.get('kind') or 'webhook')
        try:
            trigger, token = await _create(task, who, spec)
        except (ValueError, trigger_service.TriggerError) as exc:
            warnings.append(f'The {kind} trigger was not added: {exc}')
            continue
        lines.append('Trigger added: ' + describe(trigger))
        if token:
            lines.extend(_secret_lines(trigger, token))
    return lines, warnings


def _int_or_none(value: Any, field: str) -> int | None:
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ValueError(f'{field} must be a whole number')
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f'{field} must be a whole number') from None


async def _create(task: Any, who: Any, spec: dict[str, Any]):
    from cognitrix.tasks import trigger_service

    kind = trigger_service.clean_kind(str(spec.get('kind') or 'webhook'))
    target = str(spec.get('target') or '')
    if kind == 'folder':
        target = _folder_target(target)
    return await trigger_service.create(
        task, who, kind=kind, name=str(spec.get('name') or ''), match=str(spec.get('match') or ''),
        target=target, every_minutes=_int_or_none(spec.get('every_minutes'), 'every_minutes'),
        lead_minutes=_int_or_none(spec.get('lead_minutes'), 'lead_minutes'))


def _entity(task: Any) -> list[EntityRef]:
    return [EntityRef(type='task', id=str(task.id), name=task.title)]


@tool(category=TRIGGER_TOOL_CATEGORY, retryable=False, max_attempts=1, approval_mode='assigned_only')
async def add_task_trigger(kind: str, task_ref: str | None = None, name: str = '', target: str = '',
                           match: str = '', every_minutes: int | None = None,
                           lead_minutes: int | None = None, *, parent=None) -> ToolOutcome:
    """Make something other than the schedule start a run of a task. Each event starts one run, and what
    happened (the webhook body, the new mail, what changed) reaches that run as data.
    kind is one of: "webhook" (a secret URL that starts a run when something POSTs to it; the URL is
    shown once, in this result), "gmail" (new mail in the person's connected Gmail; match = text in the
    sender or subject), "page" (a web page changes; target = its address, match = a CSS selector or text
    to watch only part of it), "feed" (new items in an RSS/Atom feed or a YouTube channel; target = its
    address), "folder" (new or changed files in a folder; target = the folder, match = a file pattern
    like *.pdf), "calendar" (an event in the person's connected Google Calendar is about to start;
    match = text in its title, lead_minutes = how long before, default 10). every_minutes is how often
    page, feed, folder and calendar triggers look. Pull requests are watched with Watch Pull Request.
    For a time-based start use the task's schedule (Update Task) or Schedule Next Check instead.
    task_ref: the task's title or id; leave it out inside a task run to mean that task.
    """
    from cognitrix.tasks import trigger_service

    try:
        _require_scope('write')
        _require_scope('run')
        task = await _target_task(task_ref)
        note = await _ensure_runner(task, parent)
        trigger, token = await _create(task, _authority(), {
            'kind': kind, 'name': name, 'target': target, 'match': match,
            'every_minutes': every_minutes, 'lead_minutes': lead_minutes})
    except ToolAuthorizationError as exc:
        return ToolOutcome.failure('authorization_denied', str(exc), denied=True)
    except trigger_service.TriggerError as exc:
        return ToolOutcome.failure('invalid_trigger', str(exc))
    except ValueError as exc:
        return ToolOutcome.failure('invalid_trigger', str(exc))
    lines = [f"Trigger added to '{task.title}': " + describe(trigger)]
    if token:
        lines.extend(_secret_lines(trigger, token))
    return ToolOutcome.success('\n'.join(lines), warnings=[note] if note else [], entities=_entity(task))


@tool(category=TRIGGER_TOOL_CATEGORY, retryable=False, max_attempts=1, approval_mode='assigned_only')
async def list_task_triggers(task_ref: str | None = None) -> ToolOutcome:
    """List what starts runs of a task: its schedule and its triggers (webhook, new mail, page, feed,
    folder, calendar and pull request), with each trigger's id, whether it is on or paused, and its last
    problem. task_ref: the task's title or id; leave it out inside a task run to mean that task."""
    from cognitrix.tasks import trigger_service
    from cognitrix.tools.management import _schedule_text

    try:
        _require_scope('read')
        task = await _target_task(task_ref, edit=False)
    except ToolAuthorizationError as exc:
        return ToolOutcome.failure('authorization_denied', str(exc), denied=True)
    except ValueError as exc:
        return ToolOutcome.failure('invalid_task_reference', str(exc))
    rows = await trigger_service.for_task(task)
    lines = [f"Task '{task.title}' (id {task.id})", f'Schedule: {_schedule_text(task)}']
    if getattr(task, 'wake_pending', False) and getattr(task, 'wake_at', None):
        lines.append(f'Next check (Schedule Next Check): {task.wake_at} UTC')
    lines.append('Triggers:' if rows else 'Triggers: none')
    lines.extend(describe(row) for row in rows)
    return ToolOutcome.success('\n'.join(lines), entities=_entity(task))


@tool(category=TRIGGER_TOOL_CATEGORY, retryable=False, max_attempts=1, approval_mode='assigned_only')
async def update_task_trigger(trigger_ref: str, task_ref: str | None = None, enabled: bool | None = None,
                              name: str | None = None, match: str | None = None,
                              every_minutes: int | None = None, lead_minutes: int | None = None,
                              new_webhook_url: bool = False) -> ToolOutcome:
    """Pause (enabled false) or resume (enabled true) a task's trigger, rename it, or change what it watches
    (match, every_minutes, lead_minutes). Only what you pass changes. new_webhook_url true gives a webhook
    trigger a new secret URL (shown once) and stops the old one.
    trigger_ref: the trigger's id or name (List Task Triggers shows them). task_ref: the task's title or id;
    leave it out inside a task run to mean that task."""
    from cognitrix.tasks import trigger_service

    if (enabled is not None and not isinstance(enabled, bool)) or not isinstance(new_webhook_url, bool):
        return ToolOutcome.failure('invalid_trigger', 'enabled and new_webhook_url must be true or false')
    if (enabled is None and name is None and match is None and every_minutes is None
            and lead_minutes is None and not new_webhook_url):
        return ToolOutcome.failure('nothing_to_update', 'Pass at least one thing to change')
    try:
        _require_scope('write')
        if enabled:
            _require_scope('run')
        task = await _target_task(task_ref)
        trigger = await _find_trigger(task, trigger_ref)
        trigger = await trigger_service.update(
            trigger, _authority(), name=name, enabled=enabled, match=match,
            every_minutes=_int_or_none(every_minutes, 'every_minutes'),
            lead_minutes=_int_or_none(lead_minutes, 'lead_minutes'))
        token = await trigger_service.rotate(trigger) if new_webhook_url else None
    except ToolAuthorizationError as exc:
        return ToolOutcome.failure('authorization_denied', str(exc), denied=True)
    except (ValueError, trigger_service.TriggerError) as exc:
        return ToolOutcome.failure('invalid_trigger', str(exc))
    lines = ['Trigger updated: ' + describe(trigger)]
    if token:
        lines.extend(_secret_lines(trigger, token))
    return ToolOutcome.success('\n'.join(lines), entities=_entity(task))


# Removing a trigger asks first (a webhook's URL can't be brought back); pausing doesn't.
@tool(category=TRIGGER_TOOL_CATEGORY, retryable=False, max_attempts=1, approval_mode='risk_based')
async def delete_task_trigger(trigger_ref: str, task_ref: str | None = None) -> ToolOutcome:
    """Remove a trigger from a task for good (a webhook's URL stops working; a pull request trigger stops
    watching). To stop it for a while instead, use Update Task Trigger with enabled false.
    trigger_ref: the trigger's id or name. task_ref: the task's title or id; leave it out inside a task run
    to mean that task."""
    from cognitrix.tasks import trigger_service

    try:
        _require_scope('write')
        task = await _target_task(task_ref)
        trigger = await _find_trigger(task, trigger_ref)
        await trigger_service.delete(trigger)
    except ToolAuthorizationError as exc:
        return ToolOutcome.failure('authorization_denied', str(exc), denied=True)
    except ValueError as exc:
        return ToolOutcome.failure('invalid_trigger', str(exc))
    return ToolOutcome.success(f"Trigger '{trigger.name}' removed from '{task.title}'.", entities=_entity(task))
