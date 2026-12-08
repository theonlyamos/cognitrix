"""Tools for always-on agents: notes, self-scheduled checks and owner alerts.

Task runs get these automatically (see ``tasks/orchestrator.py``). Each one
only touches the task the current run belongs to, so they are safe under the
least-privilege authority that scheduled and webhook runs carry.
"""
from __future__ import annotations

from datetime import timedelta

from cognitrix.tasks.automation import (
    FMT,
    MESSAGE_MAX_CHARS,
    NOTES_MAX_CHARS,
    REASON_MAX_CHARS,
    TITLE_MAX_CHARS,
    WAKE_MAX_MINUTES,
    WAKE_MIN_MINUTES,
    AgentNotification,
    create_notification,
    utcnow,
)
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import EntityRef, ToolOutcome, current_execution_context

AUTOMATION_TOOL_CATEGORY = 'automation'
MAX_NOTIFICATIONS_PER_RUN = 5


class _NotInTask(Exception):
    pass


async def _current_task():
    """The live task and run this tool call belongs to."""
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.run import TaskRun

    ctx = current_execution_context()
    if not ctx.task_id or not ctx.run_id:
        raise _NotInTask('This tool only works inside a task run.')
    task = await Task.get(ctx.task_id)
    run = await TaskRun.get(ctx.run_id)
    if task is None or task.deleted_at or run is None or str(run.task_id) != str(task.id):
        raise _NotInTask('The task for this run no longer exists.')
    return task, run


def _not_in_task(exc: _NotInTask) -> ToolOutcome:
    return ToolOutcome.failure('not_in_task', str(exc))


@tool(category=AUTOMATION_TOOL_CATEGORY, retryable=False, max_attempts=1,
      approval_mode='assigned_only')
async def read_notes() -> ToolOutcome:
    """Read this task's notes: what earlier runs (and the task owner) wrote down to remember between runs."""
    try:
        task, _run = await _current_task()
    except _NotInTask as exc:
        return _not_in_task(exc)
    notes = (task.notes or '').strip()
    return ToolOutcome.success(notes or '(no notes yet)')


@tool(category=AUTOMATION_TOOL_CATEGORY, retryable=False, max_attempts=1,
      approval_mode='assigned_only')
async def update_notes(content: str, mode: str = 'replace') -> ToolOutcome:
    """Save notes for the next run of this task, such as the last value you saw or what to compare against.
    mode is "replace" (overwrite all notes) or "append" (add a line at the end). Notes hold at most 8000 characters."""
    from cognitrix.tasks.base import Task

    if mode not in ('replace', 'append'):
        return ToolOutcome.failure('invalid_mode', 'mode must be "replace" or "append"')
    try:
        task, _run = await _current_task()
    except _NotInTask as exc:
        return _not_in_task(exc)
    content = str(content or '').strip()
    if mode == 'append':
        existing = (task.notes or '').rstrip()
        content = f'{existing}\n{content}'.strip() if existing else content
    if len(content) > NOTES_MAX_CHARS:
        return ToolOutcome.failure(
            'notes_too_long',
            f'Notes would be {len(content)} characters; the limit is {NOTES_MAX_CHARS}. '
            'Summarize them and save with mode "replace".')
    await Task.update_one({'id': task.id}, {'notes': content or None})
    return ToolOutcome.success(
        f'Notes saved ({len(content)} characters).',
        entities=[EntityRef(type='task', id=str(task.id), name=task.title)])


@tool(category=AUTOMATION_TOOL_CATEGORY, retryable=False, max_attempts=1,
      approval_mode='assigned_only')
async def schedule_next_check(minutes: int, reason: str) -> ToolOutcome:
    """Run this task again after the given number of minutes (1 to 43200, which is 30 days).
    The reason is shown to that run, so say what to look at. Calling it again replaces the earlier request."""
    from cognitrix.tasks.base import Task

    if isinstance(minutes, bool) or not isinstance(minutes, int):
        return ToolOutcome.failure('invalid_minutes', 'minutes must be a whole number')
    if not WAKE_MIN_MINUTES <= minutes <= WAKE_MAX_MINUTES:
        return ToolOutcome.failure(
            'invalid_minutes', f'minutes must be between {WAKE_MIN_MINUTES} and {WAKE_MAX_MINUTES}')
    reason = str(reason or '').strip()[:REASON_MAX_CHARS]
    if not reason:
        return ToolOutcome.failure('reason_required', 'Say why the next check is needed')
    try:
        task, run = await _current_task()
    except _NotInTask as exc:
        return _not_in_task(exc)
    wake_at = (utcnow() + timedelta(minutes=minutes)).strftime(FMT)
    await Task.update_one({'id': task.id}, {
        'wake_pending': True,
        'wake_at': wake_at,
        'wake_reason': reason,
        'wake_requested_by': run.requested_by,
        'wake_authority_kind': run.authority_kind,
        'wake_authority_id': run.authority_id,
    })
    warnings = []
    if task.schedule_enabled and task.next_run_at and task.next_run_at < wake_at:
        warnings.append(
            f"The task's regular schedule runs sooner, at {task.next_run_at} UTC.")
    return ToolOutcome.success(
        f'Next check scheduled for {wake_at} UTC ({minutes} minutes from now).',
        warnings=warnings,
        entities=[EntityRef(type='task', id=str(task.id), name=task.title)])


@tool(category=AUTOMATION_TOOL_CATEGORY, retryable=False, max_attempts=1,
      approval_mode='assigned_only')
async def notify_me(title: str, message: str, urgent: bool = False) -> ToolOutcome:
    """Alert the person you work for: it shows in their Inbox and as a desktop notification.
    Use it only for something that needs their attention, not for routine progress.
    urgent: true only for something with a deadline in the next few hours or that blocks work.
    During a check-in, alerts outside quiet hours and under the person's daily limit push to their
    phone; the rest wait in the Inbox for the morning brief."""
    title = str(title or '').strip()[:TITLE_MAX_CHARS]
    message = str(message or '').strip()[:MESSAGE_MAX_CHARS]
    if not title:
        return ToolOutcome.failure('title_required', 'A notification needs a title')
    ctx = current_execution_context()
    if ctx.task_id and ctx.run_id:
        try:
            task, run = await _current_task()
        except _NotInTask as exc:
            return _not_in_task(exc)
        user_id = task.owner_id or run.requested_by
        if not user_id:
            return ToolOutcome.failure('no_owner', 'This task has no owner to notify')
        sent = await AgentNotification.find({'run_id': str(run.id)}) or []
        if len(sent) >= MAX_NOTIFICATIONS_PER_RUN:
            return ToolOutcome.failure(
                'too_many_notifications',
                f'A run can send at most {MAX_NOTIFICATIONS_PER_RUN} notifications')
        await create_notification(user_id, title, message, task_id=str(task.id), run_id=str(run.id),
                                  proactive=bool(getattr(task, 'standing_agent_id', None)),
                                  urgent=bool(urgent))
    elif ctx.user_id:
        await create_notification(ctx.user_id, title, message, session_id=ctx.session_id)
    else:
        return ToolOutcome.failure('no_owner', 'There is nobody signed in to notify')
    return ToolOutcome.success('Notification sent.')


@tool(category=AUTOMATION_TOOL_CATEGORY, retryable=False, max_attempts=1,
      approval_mode='assigned_only')
async def offer_help(title: str, why: str, plan: str) -> ToolOutcome:
    """Offer to take a piece of work off the person's hands. It shows in their Inbox with Accept and Dismiss.
    title: a few words, e.g. "Draft replies to 3 unanswered client emails".
    why: what you noticed and why it is worth doing, in a sentence or two.
    plan: exactly what you will do if they accept, written so you can follow it later without this check-in's context.
    Only works during a standing assistant's check-in. Offer only what is clearly useful; don't repeat an offer."""
    from cognitrix.tasks import standing

    title = str(title or '').strip()[:standing.OFFER_TITLE_MAX]
    why = str(why or '').strip()[:standing.OFFER_DETAILS_MAX]
    plan = str(plan or '').strip()[:standing.OFFER_PLAN_MAX]
    if not title or not plan:
        return ToolOutcome.failure('offer_incomplete', 'An offer needs a title and a plan')
    try:
        task, run = await _current_task()
    except _NotInTask as exc:
        return _not_in_task(exc)
    agent = await standing.standing_agent(task)
    if agent is None:
        return ToolOutcome.failure('not_a_check_in', 'Offers can only be made during a standing check-in.')
    result = await standing.create_offer(task, run, agent, title, why, plan)
    if isinstance(result, str):
        return ToolOutcome.failure('offer_refused', result)
    return ToolOutcome.success('Offer sent. The person will accept or dismiss it in their Inbox.')


@tool(category=AUTOMATION_TOOL_CATEGORY, retryable=False, max_attempts=1,
      approval_mode='assigned_only')
async def report_done(title: str, what: str, undo: str) -> ToolOutcome:
    """Record something you did for the person in this check-in. It shows on their Dashboard under
    "Done for you" for a week, with an Undo button that asks you to undo it.
    title: a few words, e.g. "Filed 12 receipts into Expenses/2026".
    what: what you did, with where (files, threads, tasks), in a sentence or two.
    undo: how to undo it, written so you can follow it later without this check-in's context.
    Only works during a standing check-in that may act."""
    from cognitrix.tasks import standing

    title = str(title or '').strip()[:standing.OFFER_TITLE_MAX]
    what = str(what or '').strip()[:standing.OFFER_DETAILS_MAX]
    undo = str(undo or '').strip()[:standing.OFFER_PLAN_MAX]
    if not title:
        return ToolOutcome.failure('done_incomplete', 'Say what you did in the title')
    try:
        task, run = await _current_task()
    except _NotInTask as exc:
        return _not_in_task(exc)
    agent = await standing.standing_agent(task)
    if agent is None:
        return ToolOutcome.failure('not_a_check_in', 'Report Done only works during a standing check-in.')
    result = await standing.record_done(task, run, agent, title, what, undo)
    if isinstance(result, str):
        return ToolOutcome.failure('done_refused', result)
    return ToolOutcome.success('Recorded. It shows under "Done for you" on the Dashboard.')


BRIEF_TOOL_CATEGORY = 'brief'


@tool(category=BRIEF_TOOL_CATEGORY, retryable=False, max_attempts=1,
      approval_mode='assigned_only')
async def publish_brief(summary: str, items: list[dict] | str) -> ToolOutcome:
    """Publish the person's morning brief. Call it once, at the end of a morning-brief run.
    It works only in the built-in brief of a main assistant's check-ins: never name it in the
    steps of a task you create, whose result reaches the person without it.
    summary: one or two sentences on the day ("Two replies owed and a 10:00 call; nothing is stuck.").
    items: a list of at most 8 objects {"section", "text", "why", "link"}:
      section: "today", "reply", "waiting", "stalled", "offers" or "other";
      text: one sentence the person can act on; why: a few words on why it is here;
      link (optional): an in-app path such as /tasks/<id>, or an https link.
    An empty list is fine when nothing needs them."""
    from cognitrix.assistant import brief, proactivity
    from cognitrix.tasks import standing

    try:
        task, run = await _current_task()
    except _NotInTask as exc:
        return _not_in_task(exc)
    if getattr(run, 'trigger_kind', None) != 'brief':
        return ToolOutcome.failure('not_a_brief', 'Publish Brief only works in a morning-brief run.')
    agent = await standing.standing_agent(task)
    owner = str(task.owner_id or '')
    if agent is None or not owner:
        return ToolOutcome.failure('not_a_check_in', 'This run does not belong to a main assistant.')
    try:
        cleaned = brief.clean_items(items)
    except ValueError as exc:
        return ToolOutcome.failure('invalid_items', str(exc))
    settings = await proactivity.get_settings(owner)
    day = brief.local_day(settings)
    row = await brief.publish(owner, agent, str(run.id), day, summary, cleaned)
    return ToolOutcome.success(f'Brief published for {day} with {len(cleaned)} line(s) (id {row.id}).')
