"""Start a task when new mail arrives in a connected Gmail or Outlook account.

A new-mail trigger is a ``TaskTrigger`` of kind "gmail" that points at its
owner's Gmail connection (Settings > Connected apps). Nothing calls us when
mail arrives, so the scheduler asks Gmail every couple of minutes what
changed since the last look (Gmail's history list, which is cheap) and stores
new inbox messages as one ``TriggerEvent``. From there the event is handled
exactly like a webhook: one run of the task, with the event as untrusted data.

Only the sender, subject, date and Gmail's own short snippet of each message
go into the event. The agent reads the rest with its Gmail tools, under the
usual approval rules.

Checks use Gmail's REST API with the connection's sign-in, so the Gmail API
has to be on in the Google Cloud project (the setup guide turns it on). An
Outlook connection is asked through Microsoft Graph instead
(``cognitrix/mcp/outlook.py`` ``new_mail``): what arrived in the inbox since
the newest receive time seen.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from cognitrix.app_settings import get as app_setting
from cognitrix.tasks.automation import (
    EVENT_MAX_BYTES,
    FMT,
    MAIL_KIND,
    MAX_PENDING_EVENTS,
    PENDING,
    TaskTrigger,
    TriggerEvent,
    utcnow,
)

logger = logging.getLogger('cognitrix.log')

GMAIL_API = 'https://gmail.googleapis.com/gmail/v1/users/me'
GMAIL_APP = 'gmail'
OUTLOOK_APP = 'outlook-mail'
MAIL_APPS = (GMAIL_APP, OUTLOOK_APP)
HTTP_TIMEOUT = 20
MAX_MESSAGES = 10          # per event; more are counted, not listed
MAX_HISTORY_PAGES = 3
MIN_SECONDS, DEFAULT_SECONDS = 30, 120


class MailCheckError(Exception):
    """A check failed; the message is shown to the trigger's owner."""


def check_seconds() -> int:
    try:
        return max(MIN_SECONDS, int(app_setting('COGNITRIX_MAIL_CHECK_SECONDS', '') or DEFAULT_SECONDS))
    except ValueError:
        return DEFAULT_SECONDS


async def mail_connection(owner: str | None, source_id: str | None = None, prefer: str = '') -> Any | None:
    """The owner's Gmail or Outlook connection: the one named, when given.

    ``prefer`` ('gmail' or 'outlook') picks between the two when both are
    connected; otherwise Gmail comes first.
    """
    from cognitrix.models.mcp_server import MCPServer

    if not owner:
        return None
    found = []
    for row in await MCPServer.find({'owner_id': str(owner)}) or []:
        if not getattr(row, 'enabled', True):
            continue
        if (row.catalog_id or '') not in MAIL_APPS or (row.auth_type or '') != 'oauth':
            continue
        if source_id and str(row.id) != str(source_id):
            continue
        found.append(row)
    wanted = OUTLOOK_APP if 'outlook' in prefer.lower() else GMAIL_APP
    found.sort(key=lambda r: (r.catalog_id != wanted, (r.status or '') != 'connected'))
    return found[0] if found else None


async def gmail_connection(owner: str | None, source_id: str | None = None) -> Any | None:
    """The owner's mail connection (kept for older callers; Outlook counts too)."""
    return await mail_connection(owner, source_id)


def label(row: Any) -> str:
    return 'Outlook' if (getattr(row, 'catalog_id', None) or '') == OUTLOOK_APP else 'Gmail'


async def new_mail_for(row: Any, token: str, cursor: str | None,
                       match: str = '') -> tuple[str, list[dict[str, str]], int]:
    """``new_mail`` for whichever mail app ``row`` is."""
    if label(row) == 'Outlook':
        from cognitrix.mcp import outlook

        return await outlook.new_mail(token, cursor, match)
    from cognitrix.mcp import outlook

    if cursor and cursor.startswith(outlook.CURSOR_PREFIX):
        cursor = None  # the trigger moved from Outlook to Gmail: start again from now
    return await new_mail(token, cursor, match)


async def _get(client: httpx.AsyncClient, path: str, params: Any) -> tuple[int, Any]:
    try:
        response = await client.get(f'{GMAIL_API}/{path}', params=params)
    except httpx.HTTPError:
        raise MailCheckError("Couldn't reach Gmail.")
    try:
        data = response.json() if response.content else {}
    except ValueError:
        data = {}
    return response.status_code, data


def _refused(status: int, data: Any) -> MailCheckError:
    message = ''
    if isinstance(data, dict) and isinstance(data.get('error'), dict):
        message = str(data['error'].get('message') or '')
    if status == 403 and 'has not been used' in message:
        return MailCheckError('The Gmail API is turned off in the Google Cloud project. An admin can turn it on from Settings › Connected apps › Set up.')
    return MailCheckError(f'Gmail refused the check ({status}).')


def _header(message: dict[str, Any], name: str) -> str:
    for header in (message.get('payload') or {}).get('headers') or []:
        if str(header.get('name') or '').lower() == name:
            return str(header.get('value') or '')[:300]
    return ''


def _in_inbox(labels: Any) -> bool:
    labels = set(labels or [])
    return 'INBOX' in labels and not labels & {'DRAFT', 'SENT', 'SPAM', 'TRASH'}


def _matches(mail: dict[str, str], match: str) -> bool:
    match = match.strip().lower()
    return not match or match in mail['from'].lower() or match in mail['subject'].lower()


async def new_mail(token: str, cursor: str | None, match: str = '') -> tuple[str, list[dict[str, str]], int]:
    """What arrived in the inbox since ``cursor``.

    Returns (new cursor, up to MAX_MESSAGES messages, how many more there were).
    With no cursor, or one Gmail no longer knows, only the starting point is
    returned: mail that was already there never starts a run.
    """
    headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/json'}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=headers) as client:
        async def baseline() -> str:
            status, data = await _get(client, 'profile', {'fields': 'historyId'})
            if status != 200 or not data.get('historyId'):
                raise _refused(status, data)
            return str(data['historyId'])

        if not cursor:
            return await baseline(), [], 0

        ids: list[str] = []
        unlabelled: set[str] = set()  # Gmail may list a message without its labels
        latest = cursor
        last_read = cursor  # the last history record actually read
        page: str | None = None
        for _ in range(MAX_HISTORY_PAGES):
            params: dict[str, Any] = {
                'startHistoryId': cursor, 'historyTypes': 'messageAdded', 'labelId': 'INBOX', 'maxResults': 100,
            }
            if page:
                params['pageToken'] = page
            status, data = await _get(client, 'history', params)
            if status == 404:
                return await baseline(), [], 0  # too old: start again from now
            if status != 200:
                raise _refused(status, data)
            latest = str(data.get('historyId') or latest)
            for record in data.get('history') or []:
                last_read = str(record.get('id') or last_read)
                for added in record.get('messagesAdded') or []:
                    message = added.get('message') or {}
                    message_id = str(message.get('id') or '')
                    if not message_id or message_id in ids:
                        continue
                    if 'labelIds' not in message:
                        unlabelled.add(message_id)  # judged once it has been fetched
                    elif not _in_inbox(message['labelIds']):
                        continue
                    ids.append(message_id)
            page = data.get('nextPageToken')
            if not page:
                break
        if page:
            # More than we read in one go: carry on from here next time, not from now.
            latest = last_read

        mails: list[dict[str, str]] = []
        skipped = 0
        for message_id in ids:
            if len(mails) >= MAX_MESSAGES:
                skipped += 1
                continue
            status, data = await _get(client, f'messages/{message_id}', [
                ('format', 'metadata'), ('metadataHeaders', 'From'), ('metadataHeaders', 'Subject'),
                ('metadataHeaders', 'Date'), ('metadataHeaders', 'Message-ID'),
            ])
            if status == 404:
                continue  # deleted or moved since
            if status != 200:
                raise _refused(status, data)
            if message_id in unlabelled and not _in_inbox(data.get('labelIds')):
                continue
            mail = {
                'id': str(data.get('id') or message_id),
                'thread_id': str(data.get('threadId') or ''),
                'from': _header(data, 'from'),
                'subject': _header(data, 'subject'),
                'date': _header(data, 'date'),
                'message_id': _header(data, 'message-id'),
                'snippet': str(data.get('snippet') or '')[:300],
            }
            if _matches(mail, match):
                mails.append(mail)
        return latest, mails, skipped


def _payload(account: str, mails: list[dict[str, str]], more: int) -> str:
    body: dict[str, Any] = {'account': account, 'new_messages': mails}
    if more:
        body['more_not_listed'] = more
    text = json.dumps(body, ensure_ascii=False)
    while len(text.encode('utf-8')) > EVENT_MAX_BYTES and body['new_messages']:
        body['new_messages'] = body['new_messages'][:-1]
        body['more_not_listed'] = body.get('more_not_listed', 0) + 1
        text = json.dumps(body, ensure_ascii=False)
    return text


async def _check(trigger: TaskTrigger, now: datetime) -> bool:
    """Check one trigger. True when it queued an event."""
    from cognitrix.mcp import oauth

    row = await mail_connection(trigger.owner_id, trigger.source_id)
    if row is None:
        raise MailCheckError('The mail account is no longer connected. Connect it in Settings › Connected apps.')
    app = label(row)
    try:
        token = await oauth.access_token(row)
    except oauth.ReconnectNeeded as exc:
        if exc.reason == 'disabled':
            raise MailCheckError(f'{app} is turned off in Settings › Connected apps.')
        raise MailCheckError(f'{app} needs reconnecting in Settings › Connected apps.')
    except httpx.HTTPError:
        raise MailCheckError(f"Couldn't reach {'Microsoft' if app == 'Outlook' else 'Google'} to renew the {app} sign-in.")

    cursor, mails, more = await new_mail_for(row, token, trigger.cursor, trigger.match or '')
    queued = False
    if mails:
        waiting = await TriggerEvent.find({'task_id': trigger.task_id, 'status': PENDING}) or []
        if len(waiting) >= MAX_PENDING_EVENTS:
            # Leave the cursor where it is, so this mail is seen again next time.
            raise MailCheckError('Too many events are waiting for this task; new mail will be picked up once they have run.')
        await TriggerEvent(
            trigger_id=str(trigger.id), task_id=str(trigger.task_id),
            payload=_payload(str(row.account or ''), mails, more),
            content_type='application/json', received_at=now.strftime(FMT),
        ).save()
        queued = True
    await TaskTrigger.update_one({'id': trigger.id}, {'cursor': cursor, 'error': None})
    return queued


async def poll_mail_triggers(now: datetime | None = None) -> int:
    """Check every new-mail trigger that is due. Returns how many queued an event."""
    now = now or utcnow()
    if now.tzinfo:
        now = now.astimezone(UTC).replace(tzinfo=None)
    interval = timedelta(seconds=check_seconds())
    stamp = now.strftime(FMT)
    queued = 0
    try:
        triggers = await TaskTrigger.find({'kind': MAIL_KIND}) or []
    except Exception as exc:
        if 'no such table' in str(exc).lower():
            return 0
        raise
    from cognitrix.devices import homes
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.trigger_service import poll_due_at, poll_here, still_allowed

    for trigger in triggers:
        if not trigger.enabled or not homes.ready(owner=trigger.owner_id or ''):
            continue
        due = poll_due_at(trigger, interval)
        if trigger.checked_at and due > now:
            continue
        task = await Task.get(trigger.task_id)
        if task is None and homes.owns_group(trigger.owner_id):
            continue  # its task may not have reached this device yet
        if task is None or task.deleted_at:
            # Its task is gone: stop reading the owner's mail for it.
            await TaskTrigger.update_one({'id': trigger.id}, {'enabled': False})
            continue
        if not poll_here(trigger, task, due, now):
            continue
        if not await still_allowed(trigger, task):
            continue  # paused: whoever set it up may not read this mail any more
        # Claim the check, so two processes never read the same mail twice.
        # (A trigger that was never checked has no value to compare against.)
        claim: dict[str, Any] = {'id': trigger.id}
        if trigger.checked_at is not None:
            claim['checked_at'] = trigger.checked_at
        if await TaskTrigger.update_one(claim, {'checked_at': stamp}) != 1:
            continue
        try:
            queued += 1 if await _check(trigger, now) else 0
        except MailCheckError as exc:
            if str(exc) != (trigger.error or ''):
                await TaskTrigger.update_one({'id': trigger.id}, {'error': str(exc)[:300]})
        except Exception:
            logger.exception('New-mail check failed for trigger %s', trigger.id)
    return queued
