"""Adding, changing and removing a task's triggers.

One place for the rules, used by the Automations API (Task > Notes and
triggers) and by the agent tools (``cognitrix/tools/triggers.py``): the same
checks, the same first look for watch triggers, the same authority stored on
the trigger. Errors are ``TriggerError`` with a message for the person or the
agent.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from cognitrix.tasks.automation import (
    GITHUB_KIND,
    MAIL_KIND,
    MATCH_MAX_CHARS,
    MAX_TRIGGERS_PER_TASK,
    PENDING,
    TaskTrigger,
    TriggerEvent,
    new_trigger_token,
    utcnow_str,
)

logger = logging.getLogger('cognitrix.log')

WEBHOOK = 'webhook'


class TriggerError(ValueError):
    """The trigger can't be added or changed; the message says why, in words."""


@dataclass(frozen=True)
class TriggerAuthority:
    """Who adds or turns on a trigger. Its runs use this authority."""

    owner: str | None
    """Principal key of the person (their connected apps are looked up by it)."""
    requested_by: str | None
    authority_kind: str
    authority_id: str | None


def creatable_kinds() -> tuple[str, ...]:
    from cognitrix.tasks import watch_triggers as watch

    return (WEBHOOK, MAIL_KIND, *watch.WATCH_KINDS)


def clean_kind(kind: str | None) -> str:
    kind = (kind or WEBHOOK).strip().lower()
    aliases = {'email': MAIL_KIND, 'mail': MAIL_KIND, 'rss': 'feed', 'youtube': 'feed', 'web_page': 'page',
               'webpage': 'page', 'url': 'page', 'directory': 'folder'}
    return aliases.get(kind, kind)


async def create(task: Any, who: TriggerAuthority, *, kind: str = WEBHOOK, name: str = '', match: str = '',
                 target: str = '', every_minutes: int | None = None,
                 lead_minutes: int | None = None) -> tuple[TaskTrigger, str | None]:
    """Add a trigger to ``task``. Returns it, and the webhook secret (only
    for a webhook: it is never stored and can't be shown again)."""
    if not task.assigned_agents:
        raise TriggerError('Assign an agent or team to the task first')
    existing = await TaskTrigger.find({'task_id': str(task.id)}) or []
    if len(existing) >= MAX_TRIGGERS_PER_TASK:
        raise TriggerError(f'A task can have at most {MAX_TRIGGERS_PER_TASK} triggers')
    kind = clean_kind(kind)
    name, match = str(name or '').strip(), str(match or '').strip()[:MATCH_MAX_CHARS]
    token, token_hash = new_trigger_token()
    base = dict(task_id=str(task.id), owner_id=who.owner, requested_by=who.requested_by,
                authority_kind=who.authority_kind, authority_id=who.authority_id)
    if kind == MAIL_KIND:
        from cognitrix.tasks.mail_triggers import gmail_connection

        gmail = await gmail_connection(who.owner)
        if gmail is None or (gmail.status or '') != 'connected':
            raise TriggerError('Connect Gmail in Settings › Connected apps first')
        if any(row.kind == MAIL_KIND for row in existing):
            raise TriggerError('This task already starts on new mail')
        trigger = TaskTrigger(
            **base,
            name=name[:80] or f'New mail in {gmail.account or "Gmail"}',
            kind=MAIL_KIND,
            # Never usable as a URL: the receiver only serves webhook triggers.
            token_hash=token_hash,
            source_id=str(gmail.id),
            match=match,
        )
        await trigger.save()
        return trigger, None

    from cognitrix.tasks import watch_triggers as watch

    if kind in watch.WATCH_KINDS:
        try:
            target = watch.clean_target(kind, target)
        except watch.WatchError as exc:
            raise TriggerError(str(exc)) from exc
        if kind == watch.CALENDAR:
            from cognitrix.meetings.calendar_calls import calendar_connection

            calendar = await calendar_connection(who.owner) if who.owner else None
            if calendar is None or (calendar.status or '') != 'connected':
                raise TriggerError('Connect Google Calendar in Settings › Connected apps first')
        default_name = {
            watch.PAGE: f'Changes on {target}', watch.FEED: f'New items in {target}',
            watch.FOLDER: f'Files in {target}', watch.CALENDAR: 'Event about to start',
        }[kind]
        trigger = TaskTrigger(
            **base,
            name=(name or default_name)[:80],
            kind=kind,
            token_hash=token_hash,  # never usable as a URL: only webhook triggers are served
            source_id=target or None,
            match=match,
            every_minutes=watch.clean_minutes(kind, every_minutes),
            cursor=json.dumps({'lead': watch.clean_lead(lead_minutes)}) if kind == watch.CALENDAR else None,
            # Checked "now" from the start: the timed check must not look at
            # it while the first look below is still running, or one event
            # could start two runs.
            checked_at=utcnow_str(),
        )
        await trigger.save()
        try:
            # The first look records what is there now, and says at once if it can't be read.
            await watch.check_now(trigger)
            await TaskTrigger.update_many({'id': trigger.id}, {'checked_at': utcnow_str()})
        except watch.WatchError as exc:
            await TaskTrigger.delete_many({'id': trigger.id})
            raise TriggerError(str(exc)) from exc
        except Exception:
            logger.exception('First look failed for a new %s trigger', kind)
        return trigger, None

    if kind == GITHUB_KIND:
        raise TriggerError('Pull request triggers are added with Watch Pull Request')
    if kind != WEBHOOK:
        raise TriggerError(f'Unknown kind of trigger "{kind}". Use one of: {", ".join(creatable_kinds())}')
    trigger = TaskTrigger(
        **base,
        name=name[:80] or 'Webhook',
        token_hash=token_hash,
        token_hint=token[-4:],
    )
    await trigger.save()
    return trigger, token


async def update(trigger: TaskTrigger, who: TriggerAuthority, *, name: str | None = None,
                 enabled: bool | None = None, match: str | None = None, every_minutes: int | None = None,
                 lead_minutes: int | None = None) -> TaskTrigger:
    """Rename, pause or resume, or change what a trigger watches. Only what is passed changes."""
    from cognitrix.tasks import watch_triggers as watch

    updates: dict[str, Any] = {}
    if name is not None:
        updates['name'] = name.strip()[:80] or 'Webhook'
    if match is not None and (trigger.kind == MAIL_KIND or trigger.kind in watch.WATCH_KINDS):
        updates['match'] = match.strip()[:MATCH_MAX_CHARS]
        if trigger.kind in (watch.PAGE, watch.FOLDER) and updates['match'] != (trigger.match or ''):
            updates['cursor'] = None  # another part is watched now: start from what is there
    if trigger.kind in watch.WATCH_KINDS:
        if every_minutes is not None:
            updates['every_minutes'] = watch.clean_minutes(trigger.kind, every_minutes)
        if lead_minutes is not None and trigger.kind == watch.CALENDAR:
            state = watch.state_of(trigger)
            state['lead'] = watch.clean_lead(lead_minutes)
            updates['cursor'] = json.dumps(state)
    if enabled is not None:
        updates['enabled'] = enabled
        if enabled:
            if trigger.kind == MAIL_KIND or trigger.kind in (watch.PAGE, watch.FEED, watch.FOLDER):
                # Mail or changes that came while it was off don't start runs later.
                updates.update(cursor=None, error=None)
            # Turning it back on hands the trigger the current authority.
            updates.update(requested_by=who.requested_by, authority_kind=who.authority_kind,
                           authority_id=who.authority_id)
    if updates:
        await TaskTrigger.update_one({'id': trigger.id}, dict(updates))
        for key, value in updates.items():
            setattr(trigger, key, value)
    return trigger


async def delete(trigger: TaskTrigger) -> None:
    """Remove a trigger, stop the pull request watch behind it, and drop its waiting events."""
    if trigger.kind == GITHUB_KIND and trigger.source_id:
        from cognitrix.tasks import pr_watch

        watch = await pr_watch.PullRequestWatch.get(trigger.source_id)
        if watch is not None:
            if watch.status == pr_watch.WATCHING:
                await pr_watch.stop(watch, 'Its trigger was deleted from the task.')
            await pr_watch.PullRequestWatch.delete_many({'id': watch.id})
    await TaskTrigger.delete_many({'id': trigger.id})
    for event in await TriggerEvent.find({'trigger_id': trigger.id, 'status': PENDING}) or []:
        await TriggerEvent.update_one({'id': event.id, 'status': PENDING},
                                      {'status': 'dropped', 'error': 'trigger deleted'})


async def rotate(trigger: TaskTrigger) -> str:
    """A new webhook secret; the old URL stops working at once."""
    if trigger.kind != WEBHOOK:
        raise TriggerError('Only webhook triggers have a URL')
    token, token_hash = new_trigger_token()
    await TaskTrigger.update_one({'id': trigger.id}, {'token_hash': token_hash, 'token_hint': token[-4:]})
    trigger.token_hash, trigger.token_hint = token_hash, token[-4:]
    return token


async def for_task(task: Any) -> list[TaskTrigger]:
    rows = await TaskTrigger.find({'task_id': str(task.id)}) or []
    rows.sort(key=lambda row: str(row.json().get('created_at') or ''))
    return rows
