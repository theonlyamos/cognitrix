"""Outlook mail, calendar and contacts through Microsoft Graph.

Microsoft's own MCP servers for Outlook (Work IQ / Agent 365) only work for
work or school tenants with a Microsoft 365 Copilot license, so Outlook is a
"native" connected app (``CatalogApp.native``): there is no MCP server, and
every tool here calls Microsoft Graph's REST API with the person's own
sign-in (the ``microsoft`` provider in ``cognitrix/mcp/oauth.py``). That
works for personal accounts (Outlook.com, Hotmail, Live) and for work or
school accounts alike.

The tools are registered in ``cognitrix/mcp/native.py`` (``APP_TOOLS`` and
``OPTION_TOOLS``), so agents list, search, allow and call them like any other
connected app's tools. Reading never asks first; drafts, flags and moves ask
like any tool that changes something; sending, calendar changes and contact
changes are options the person turns on, and each one asks first.

``new_mail`` and ``upcoming_events`` give the new-mail trigger
(``cognitrix/tasks/mail_triggers.py``), the assistant's mail check and the
calendar features (``cognitrix/meetings/calendar_calls.py``) what they read
from Gmail and Google Calendar, in the same shapes.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from cognitrix.mcp.native import NativeTool, NativeToolError, _schema

GRAPH = 'https://graph.microsoft.com/v1.0'
HTTP_TIMEOUT = 30
BODY_MAX_CHARS = 20000
MAIL_APP, CALENDAR_APP, CONTACTS_APP = 'outlook-mail', 'outlook-calendar', 'outlook-contacts'
LABEL = {MAIL_APP: 'Outlook', CALENDAR_APP: 'Outlook Calendar', CONTACTS_APP: 'Outlook Contacts'}

_MESSAGE_FIELDS = ('id,conversationId,subject,from,toRecipients,ccRecipients,receivedDateTime,isRead,'
                   'hasAttachments,bodyPreview,flag,categories,internetMessageId,webLink,parentFolderId')
_EVENT_FIELDS = ('id,subject,start,end,location,organizer,attendees,isAllDay,isCancelled,isOnlineMeeting,'
                 'onlineMeeting,onlineMeetingUrl,webLink,showAs,responseStatus,bodyPreview,seriesMasterId,type,'
                 'isOrganizer')
_CONTACT_FIELDS = ('id,displayName,givenName,surname,emailAddresses,businessPhones,mobilePhone,homePhones,'
                   'companyName,jobTitle,personalNotes')


# --- calling Graph ------------------------------------------------------------

def _graph_error(status: int, data: Any, app: str) -> NativeToolError:
    error = data.get('error') if isinstance(data, dict) else None
    code = str((error or {}).get('code') or '') if isinstance(error, dict) else ''
    message = str((error or {}).get('message') or '') if isinstance(error, dict) else ''
    if status == 401:
        return NativeToolError(f'{app} refused the sign-in. Tell the person to reconnect {app} in Settings › '
                               'Connected apps.')
    if status == 403 or code in ('ErrorAccessDenied', 'Authorization_RequestDenied'):
        return NativeToolError(
            f"{app} refused: this connection doesn't have permission for that. Tell the person to turn on the "
            f'option for it in Settings › Connected apps and reconnect {app}.')
    if status == 404:
        return NativeToolError(f'{app} has no item with that id (it may have been moved or deleted).')
    if code == 'MailboxNotEnabledForRESTAPI':
        return NativeToolError(f'This Microsoft account has no Outlook mailbox that {app} can reach.')
    return NativeToolError(f'{app} refused the request ({status}). {message[:300]}'.strip())


async def graph(method: str, path: str, token: str, *, app: str = 'Outlook', params: Any = None,
                body: Any = None, prefer: list[str] | None = None) -> Any:
    """Call Microsoft Graph. ``path`` starts with /me, or is a full nextLink address."""
    url = path if path.startswith('https://') else f'{GRAPH}{path}'
    headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/json'}
    if prefer:
        headers['Prefer'] = ', '.join(prefer)
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.request(method, url, headers=headers, params=params, json=body)
    except httpx.HTTPError:
        raise NativeToolError(f"Couldn't reach {app}. Try again in a moment.")
    try:
        data = response.json() if response.content else {}
    except ValueError:
        data = {}
    if response.status_code >= 400:
        raise _graph_error(response.status_code, data, app)
    return data


def _seg(value: Any, what: str) -> str:
    """One id as a path segment."""
    text = str(value or '').strip()
    if not text:
        raise NativeToolError(f'Give the {what}.')
    return quote(text, safe='')


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _limit(args: dict[str, Any], default: int, most: int) -> int:
    try:
        return max(1, min(most, int(args.get('limit') or default)))
    except (TypeError, ValueError):
        return default


# --- mail -------------------------------------------------------------------

def _address(entry: Any) -> str:
    email = (entry or {}).get('emailAddress') or {}
    name, address = str(email.get('name') or ''), str(email.get('address') or '')
    if name and address and name != address:
        return f'{name} <{address}>'
    return address or name


def _recipients(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        value = [v for v in value.replace(';', ',').split(',')]
    found = []
    for item in value or []:
        address = str(item or '').strip()
        if address:
            found.append({'emailAddress': {'address': address}})
    return found


def _mail_summary(message: dict[str, Any]) -> dict[str, Any]:
    flag = (message.get('flag') or {}).get('flagStatus')
    summary = {
        'id': message.get('id'),
        'conversation_id': message.get('conversationId'),
        'from': _address(message.get('from')),
        'to': [_address(r) for r in message.get('toRecipients') or []],
        'subject': message.get('subject') or '',
        'received': message.get('receivedDateTime'),
        'is_read': message.get('isRead'),
        'has_attachments': message.get('hasAttachments'),
        'preview': str(message.get('bodyPreview') or '')[:300],
    }
    if flag and flag != 'notFlagged':
        summary['flag'] = flag
    if message.get('categories'):
        summary['categories'] = message['categories']
    return summary


def _full_message(message: dict[str, Any]) -> dict[str, Any]:
    body = str((message.get('body') or {}).get('content') or '')
    full = {
        **_mail_summary(message),
        'cc': [_address(r) for r in message.get('ccRecipients') or []],
        'internet_message_id': message.get('internetMessageId'),
        'body': body[:BODY_MAX_CHARS],
        'web_link': message.get('webLink'),
    }
    if len(body) > BODY_MAX_CHARS:
        full['body_cut_at_chars'] = BODY_MAX_CHARS
    full.pop('preview', None)
    return full


_TEXT_BODY = 'outlook.body-content-type="text"'


def _kql(text: str) -> str:
    return text.replace('\\', ' ').replace('"', '\\"')


def _folder_path(folder: Any) -> str:
    folder = str(folder or '').strip()
    return f'/me/mailFolders/{quote(folder, safe="")}/messages' if folder else '/me/messages'


async def _search_mail(token: str, args: dict[str, Any]) -> str:
    limit = _limit(args, 15, 50)
    words = [str(args.get('query') or '').strip()]
    if args.get('from'):
        words.append(f'from:{str(args["from"]).strip()}')
    if args.get('unread_only'):
        words.append('isread:false')
    kql = ' '.join(w for w in words if w)
    folder = args.get('folder') or ('' if kql else 'inbox')
    params: dict[str, Any] = {'$top': limit, '$select': _MESSAGE_FIELDS}
    if kql:
        params['$search'] = f'"{_kql(kql)}"'
    else:
        params['$orderby'] = 'receivedDateTime desc'
    data = await graph('GET', _folder_path(folder), token, params=params)
    messages = [_mail_summary(m) for m in data.get('value') or []]
    return _dump({'messages': messages, 'more': bool(data.get('@odata.nextLink'))})


async def _list_mail_folders(token: str, args: dict[str, Any]) -> str:
    data = await graph('GET', '/me/mailFolders', token, params={
        '$top': 100, '$select': 'id,displayName,unreadItemCount,totalItemCount,childFolderCount'})
    return _dump({'folders': [{
        'id': f.get('id'), 'name': f.get('displayName'), 'unread': f.get('unreadItemCount'),
        'total': f.get('totalItemCount'), 'subfolders': f.get('childFolderCount'),
    } for f in data.get('value') or []],
        'well_known_names': ['inbox', 'drafts', 'sentitems', 'deleteditems', 'archive', 'junkemail']})


async def _read_message(token: str, args: dict[str, Any]) -> str:
    message_id = _seg(args.get('message_id'), 'message_id')
    message = await graph('GET', f'/me/messages/{message_id}', token,
                          params={'$select': _MESSAGE_FIELDS + ',body'}, prefer=[_TEXT_BODY])
    full = _full_message(message)
    if message.get('hasAttachments'):
        found = await graph('GET', f'/me/messages/{message_id}/attachments', token,
                            params={'$select': 'id,name,contentType,size,isInline'})
        full['attachments'] = [{'name': a.get('name'), 'type': a.get('contentType'), 'size': a.get('size')}
                               for a in found.get('value') or [] if not a.get('isInline')]
    return _dump(full)


async def _read_conversation(token: str, args: dict[str, Any]) -> str:
    conversation = str(args.get('conversation_id') or '').strip()
    if not conversation:
        raise NativeToolError('Give the conversation_id (from search_mail or read_message).')
    limit = _limit(args, 25, 50)
    data = await graph('GET', '/me/messages', token, params={
        '$filter': f"conversationId eq '{conversation.replace(chr(39), chr(39) * 2)}'",
        '$select': _MESSAGE_FIELDS + ',body', '$top': limit,
    }, prefer=[_TEXT_BODY])
    messages = sorted(data.get('value') or [], key=lambda m: str(m.get('receivedDateTime') or ''))
    return _dump({'messages': [_full_message(m) for m in messages]})


def _message_body(args: dict[str, Any], *, need_to: bool = True) -> dict[str, Any]:
    to = _recipients(args.get('to'))
    if need_to and not to:
        raise NativeToolError('Give at least one address in "to".')
    html = str(args.get('html_body') or '')
    message: dict[str, Any] = {
        'subject': str(args.get('subject') or ''),
        'body': {'contentType': 'HTML', 'content': html} if html
        else {'contentType': 'Text', 'content': str(args.get('body') or '')},
        'toRecipients': to,
    }
    if args.get('cc'):
        message['ccRecipients'] = _recipients(args['cc'])
    if args.get('bcc'):
        message['bccRecipients'] = _recipients(args['bcc'])
    return message


async def _create_draft(token: str, args: dict[str, Any]) -> str:
    draft = await graph('POST', '/me/messages', token, body=_message_body(args, need_to=False))
    return _dump({'draft_id': draft.get('id'), 'web_link': draft.get('webLink'),
                  'note': 'Saved in Drafts. It is not sent.'})


async def _reply_draft(token: str, args: dict[str, Any]) -> str:
    message_id = _seg(args.get('message_id'), 'message_id')
    action = 'createReplyAll' if args.get('reply_all') else 'createReply'
    draft = await graph('POST', f'/me/messages/{message_id}/{action}', token,
                        body={'comment': str(args.get('body') or '')})
    return _dump({'draft_id': draft.get('id'), 'web_link': draft.get('webLink'),
                  'note': 'Reply saved in Drafts. It is not sent.'})


async def _update_message(token: str, args: dict[str, Any]) -> str:
    message_id = _seg(args.get('message_id'), 'message_id')
    change: dict[str, Any] = {}
    if 'is_read' in args:
        change['isRead'] = bool(args['is_read'])
    if 'flagged' in args:
        change['flag'] = {'flagStatus': 'flagged' if args['flagged'] else 'notFlagged'}
    if 'categories' in args:
        change['categories'] = [str(c) for c in args.get('categories') or []]
    if not change:
        raise NativeToolError('Say what to change: is_read, flagged or categories.')
    await graph('PATCH', f'/me/messages/{message_id}', token, body=change)
    return _dump({'updated': True, 'message_id': args.get('message_id')})


async def _move_message(token: str, args: dict[str, Any]) -> str:
    message_id = _seg(args.get('message_id'), 'message_id')
    destination = str(args.get('destination') or '').strip()
    if not destination:
        raise NativeToolError('Give the destination folder: a folder id, or inbox, archive, deleteditems or junkemail.')
    moved = await graph('POST', f'/me/messages/{message_id}/move', token, body={'destinationId': destination})
    return _dump({'moved': True, 'new_message_id': moved.get('id'), 'folder': destination})


async def _send_email(token: str, args: dict[str, Any]) -> str:
    await graph('POST', '/me/sendMail', token, body={
        'message': _message_body(args), 'saveToSentItems': args.get('save_to_sent', True) is not False})
    return _dump({'sent': True})


async def _reply(token: str, args: dict[str, Any]) -> str:
    message_id = _seg(args.get('message_id'), 'message_id')
    action = 'replyAll' if args.get('reply_all') else 'reply'
    await graph('POST', f'/me/messages/{message_id}/{action}', token, body={'comment': str(args.get('body') or '')})
    return _dump({'sent': True, 'reply_to': args.get('message_id')})


async def _send_draft(token: str, args: dict[str, Any]) -> str:
    draft_id = _seg(args.get('draft_id'), 'draft_id')
    await graph('POST', f'/me/messages/{draft_id}/send', token)
    return _dump({'sent': True, 'draft_id': args.get('draft_id')})


_READS = {'readOnlyHint': True, 'openWorldHint': True}
_CHANGES = {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': True}
_ASKS = {'readOnlyHint': False, 'destructiveHint': True, 'openWorldHint': True}
_LIST = {'type': 'array', 'items': {'type': 'string'}}
_MESSAGE = {'message_id': {'type': 'string', 'description': 'The message id (from search_mail).'}}
_COMPOSE = {
    'to': {**_LIST, 'description': 'Recipient addresses.'},
    'subject': {'type': 'string', 'description': 'Subject line.'},
    'body': {'type': 'string', 'description': 'Plain text of the message.'},
    'cc': {**_LIST, 'description': 'Cc addresses.'},
    'bcc': {**_LIST, 'description': 'Bcc addresses.'},
    'html_body': {'type': 'string', 'description': 'HTML version of the message; used instead of body.'},
}

MAIL_TOOLS = (
    NativeTool(
        name='search_mail',
        description=(
            'Search the connected Outlook mailbox, newest first. With no query it lists the newest mail in the '
            'folder (the inbox by default). query uses Outlook search syntax, e.g. "invoice", '
            '"subject:report", "hasattachments:true", "received>=2026-12-01".'),
        input_schema=_schema({
            'query': {'type': 'string', 'description': 'What to look for. Empty lists the newest mail.'},
            'from': {'type': 'string', 'description': 'Only mail from this address or name.'},
            'unread_only': {'type': 'boolean', 'description': 'Only unread mail.'},
            'folder': {'type': 'string', 'description': 'A folder id or name like inbox, sentitems, archive. '
                                                         'Empty searches every folder (inbox when no query).'},
            'limit': {'type': 'integer', 'description': 'How many to return, at most 50 (default 15).'},
        }, []),
        handler=_search_mail,
        annotations={**_READS, 'title': 'Search mail'},
    ),
    NativeTool(
        name='list_mail_folders',
        description='List the mail folders of the connected Outlook mailbox with their unread counts.',
        input_schema=_schema({}, []),
        handler=_list_mail_folders,
        annotations={**_READS, 'title': 'List mail folders'},
    ),
    NativeTool(
        name='read_message',
        description='Read one Outlook message in full: sender, recipients, body as text and attachment names.',
        input_schema=_schema(_MESSAGE, ['message_id']),
        handler=_read_message,
        annotations={**_READS, 'title': 'Read message'},
    ),
    NativeTool(
        name='read_conversation',
        description='Read every message of an Outlook conversation (thread), oldest first.',
        input_schema=_schema({
            'conversation_id': {'type': 'string', 'description': 'The conversation_id from search_mail.'},
            'limit': {'type': 'integer', 'description': 'At most this many messages (default 25).'},
        }, ['conversation_id']),
        handler=_read_conversation,
        annotations={**_READS, 'title': 'Read conversation'},
    ),
    NativeTool(
        name='create_draft',
        description='Save a new email as a draft in the connected Outlook mailbox. Nothing is sent.',
        input_schema=_schema(_COMPOSE, []),
        handler=_create_draft,
        annotations={**_CHANGES, 'title': 'Create draft'},
    ),
    NativeTool(
        name='create_reply_draft',
        description='Save a reply to an Outlook message as a draft (with the quoted original). Nothing is sent.',
        input_schema=_schema({
            **_MESSAGE,
            'body': {'type': 'string', 'description': 'Text of the reply, above the quoted original.'},
            'reply_all': {'type': 'boolean', 'description': 'Reply to everyone on the message.'},
        }, ['message_id', 'body']),
        handler=_reply_draft,
        annotations={**_CHANGES, 'title': 'Create reply draft'},
    ),
    NativeTool(
        name='update_message',
        description='Mark an Outlook message read or unread, flag or unflag it, or set its categories.',
        input_schema=_schema({
            **_MESSAGE,
            'is_read': {'type': 'boolean', 'description': 'True marks it read, false unread.'},
            'flagged': {'type': 'boolean', 'description': 'True flags it, false clears the flag.'},
            'categories': {**_LIST, 'description': 'The categories it should have (replaces the current ones).'},
        }, ['message_id']),
        handler=_update_message,
        annotations={**_CHANGES, 'title': 'Update message'},
    ),
    NativeTool(
        name='move_message',
        description=('Move an Outlook message to another folder. Use "archive" to archive it and '
                     '"deleteditems" to delete it.'),
        input_schema=_schema({
            **_MESSAGE,
            'destination': {'type': 'string', 'description': 'A folder id, or inbox, archive, deleteditems, junkemail.'},
        }, ['message_id', 'destination']),
        handler=_move_message,
        annotations={**_ASKS, 'title': 'Move message'},
    ),
)

MAIL_SEND_TOOLS = (
    NativeTool(
        name='send_email',
        description='Send a new email from the connected Outlook account. A copy is kept in Sent Items.',
        input_schema=_schema({
            **_COMPOSE,
            'save_to_sent': {'type': 'boolean', 'description': 'Keep a copy in Sent Items (default true).'},
        }, ['to', 'subject', 'body']),
        handler=_send_email,
        annotations={**_ASKS, 'title': 'Send email'},
    ),
    NativeTool(
        name='reply_to_message',
        description='Reply to an Outlook message right away (sent, with the quoted original).',
        input_schema=_schema({
            **_MESSAGE,
            'body': {'type': 'string', 'description': 'Text of the reply.'},
            'reply_all': {'type': 'boolean', 'description': 'Reply to everyone on the message.'},
        }, ['message_id', 'body']),
        handler=_reply,
        annotations={**_ASKS, 'title': 'Reply to message'},
    ),
    NativeTool(
        name='send_draft',
        description='Send a draft that is already saved in the connected Outlook mailbox, exactly as it is.',
        input_schema=_schema({'draft_id': {'type': 'string', 'description': 'The draft id.'}}, ['draft_id']),
        handler=_send_draft,
        annotations={**_ASKS, 'title': 'Send draft'},
    ),
)


# --- calendar -------------------------------------------------------------------

async def _mailbox_zone(token: str) -> str:
    """The person's own time zone in Outlook, or UTC when it can't be read."""
    try:
        data = await graph('GET', '/me/mailboxSettings/timeZone', token, app='Outlook Calendar')
    except NativeToolError:
        return 'UTC'
    return str(data.get('value') or 'UTC')


def _iso(value: Any, what: str) -> datetime:
    text = str(value or '').strip()
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        raise NativeToolError(f'{what} must be an ISO date and time, e.g. 2026-12-03T14:00:00 or 2026-12-03T14:00:00Z.')


def _range_param(value: Any, what: str) -> str:
    moment = _iso(value, what)
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return moment.strftime('%Y-%m-%dT%H:%M:%S')


def _when(value: Any, zone: str, what: str, *, all_day: bool = False) -> dict[str, str]:
    """A Graph dateTimeTimeZone. A time with an offset is sent as UTC."""
    moment = _iso(value, what)
    if moment.tzinfo is not None:
        moment, zone = moment.astimezone(UTC).replace(tzinfo=None), 'UTC'
    if all_day:
        moment = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return {'dateTime': moment.strftime('%Y-%m-%dT%H:%M:%S'), 'timeZone': zone}


def _event_summary(event: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    organizer = (event.get('organizer') or {})
    summary = {
        'id': event.get('id'),
        'subject': event.get('subject') or '',
        'start': (event.get('start') or {}).get('dateTime'),
        'end': (event.get('end') or {}).get('dateTime'),
        'time_zone': (event.get('start') or {}).get('timeZone'),
        'all_day': event.get('isAllDay'),
        'location': (event.get('location') or {}).get('displayName') or '',
        'organizer': _address(organizer),
        'my_response': (event.get('responseStatus') or {}).get('response'),
        'show_as': event.get('showAs'),
        'online_meeting_link': ((event.get('onlineMeeting') or {}).get('joinUrl')
                                or event.get('onlineMeetingUrl') or ''),
    }
    if event.get('isCancelled'):
        summary['cancelled'] = True
    if event.get('seriesMasterId'):
        summary['series_id'] = event['seriesMasterId']
    attendees = event.get('attendees') or []
    if full:
        summary['attendees'] = [{
            'who': _address(a), 'type': a.get('type'),
            'response': (a.get('status') or {}).get('response'),
        } for a in attendees]
        summary['body'] = str((event.get('body') or {}).get('content') or '')[:BODY_MAX_CHARS]
        summary['web_link'] = event.get('webLink')
    else:
        summary['attendee_count'] = len(attendees)
        summary['preview'] = str(event.get('bodyPreview') or '')[:200]
    return summary


async def _list_calendars(token: str, args: dict[str, Any]) -> str:
    data = await graph('GET', '/me/calendars', token, app='Outlook Calendar',
                       params={'$top': 100, '$select': 'id,name,isDefaultCalendar,canEdit,owner'})
    return _dump({'calendars': [{
        'id': c.get('id'), 'name': c.get('name'), 'default': c.get('isDefaultCalendar'),
        'can_edit': c.get('canEdit'), 'owner': _address({'emailAddress': c.get('owner') or {}}),
    } for c in data.get('value') or []]})


async def _list_events(token: str, args: dict[str, Any]) -> str:
    now = datetime.now(UTC).replace(tzinfo=None)
    start = _range_param(args['start'], 'start') if args.get('start') else now.strftime('%Y-%m-%dT%H:%M:%S')
    end = (_range_param(args['end'], 'end') if args.get('end')
           else (datetime.fromisoformat(start) + timedelta(days=7)).strftime('%Y-%m-%dT%H:%M:%S'))
    zone = str(args.get('time_zone') or '') or await _mailbox_zone(token)
    calendar = str(args.get('calendar_id') or '').strip()
    path = f'/me/calendars/{quote(calendar, safe="")}/calendarView' if calendar else '/me/calendarView'
    limit = _limit(args, 50, 200)
    data = await graph('GET', path, token, app='Outlook Calendar', params={
        'startDateTime': start, 'endDateTime': end, '$orderby': 'start/dateTime',
        '$top': limit, '$select': _EVENT_FIELDS,
    }, prefer=[f'outlook.timezone="{zone}"'])
    events = [_event_summary(e) for e in data.get('value') or []]
    query = str(args.get('query') or '').strip().lower()
    if query:
        events = [e for e in events if query in f"{e['subject']} {e['location']} {e['organizer']}".lower()]
    return _dump({'from_utc': start, 'to_utc': end, 'times_in': zone, 'events': events,
                  'more': bool(data.get('@odata.nextLink'))})


async def _get_event(token: str, args: dict[str, Any]) -> str:
    event_id = _seg(args.get('event_id'), 'event_id')
    zone = str(args.get('time_zone') or '') or await _mailbox_zone(token)
    event = await graph('GET', f'/me/events/{event_id}', token, app='Outlook Calendar',
                        params={'$select': _EVENT_FIELDS + ',body'},
                        prefer=[f'outlook.timezone="{zone}"', _TEXT_BODY])
    return _dump(_event_summary(event, full=True))


async def _get_schedule(token: str, args: dict[str, Any]) -> str:
    people = [str(p).strip() for p in args.get('people') or [] if str(p).strip()]
    if not people:
        raise NativeToolError('Give at least one address in "people".')
    zone = str(args.get('time_zone') or '') or await _mailbox_zone(token)
    body = {
        'schedules': people[:20],
        'startTime': _when(args.get('start'), zone, 'start'),
        'endTime': _when(args.get('end'), zone, 'end'),
        'availabilityViewInterval': max(5, min(1440, int(args.get('interval_minutes') or 30))),
    }
    data = await graph('POST', '/me/calendar/getSchedule', token, app='Outlook Calendar', body=body,
                       prefer=[f'outlook.timezone="{zone}"'])
    return _dump({'times_in': zone, 'schedules': [{
        'who': s.get('scheduleId'),
        'busy': [{'start': (i.get('start') or {}).get('dateTime'), 'end': (i.get('end') or {}).get('dateTime'),
                  'status': i.get('status')} for i in s.get('scheduleItems') or []],
        'error': (s.get('error') or {}).get('message'),
    } for s in data.get('value') or []]})


def _event_fields(args: dict[str, Any], zone: str, *, creating: bool) -> dict[str, Any]:
    event: dict[str, Any] = {}
    all_day = bool(args.get('all_day'))
    if 'subject' in args:
        event['subject'] = str(args['subject'])
    if args.get('start'):
        event['start'] = _when(args['start'], zone, 'start', all_day=all_day)
    if args.get('end'):
        event['end'] = _when(args['end'], zone, 'end', all_day=all_day)
    elif creating and event.get('start'):
        start = datetime.fromisoformat(event['start']['dateTime'])
        event['end'] = {'dateTime': (start + (timedelta(days=1) if all_day else timedelta(hours=1))
                                     ).strftime('%Y-%m-%dT%H:%M:%S'), 'timeZone': event['start']['timeZone']}
    if 'all_day' in args:
        event['isAllDay'] = all_day
    if 'location' in args:
        event['location'] = {'displayName': str(args['location'] or '')}
    if 'body' in args:
        event['body'] = {'contentType': 'Text', 'content': str(args['body'] or '')}
    if 'attendees' in args:
        event['attendees'] = [{**r, 'type': 'required'} for r in _recipients(args['attendees'])]
    if args.get('online_meeting'):
        event['isOnlineMeeting'] = True
    if creating and not event.get('start'):
        raise NativeToolError('Give the start time.')
    return event


async def _create_event(token: str, args: dict[str, Any]) -> str:
    zone = str(args.get('time_zone') or '') or await _mailbox_zone(token)
    calendar = str(args.get('calendar_id') or '').strip()
    path = f'/me/calendars/{quote(calendar, safe="")}/events' if calendar else '/me/events'
    event = await graph('POST', path, token, app='Outlook Calendar',
                        body=_event_fields(args, zone, creating=True), prefer=[f'outlook.timezone="{zone}"'])
    return _dump({'created': True, **_event_summary(event)})


async def _update_event(token: str, args: dict[str, Any]) -> str:
    event_id = _seg(args.get('event_id'), 'event_id')
    zone = str(args.get('time_zone') or '') or await _mailbox_zone(token)
    change = _event_fields(args, zone, creating=False)
    if not change:
        raise NativeToolError('Say what to change.')
    event = await graph('PATCH', f'/me/events/{event_id}', token, app='Outlook Calendar', body=change,
                        prefer=[f'outlook.timezone="{zone}"'])
    return _dump({'updated': True, **_event_summary(event)})


async def _delete_event(token: str, args: dict[str, Any]) -> str:
    event_id = _seg(args.get('event_id'), 'event_id')
    comment = str(args.get('comment') or '').strip()
    if args.get('cancel_for_attendees'):
        await graph('POST', f'/me/events/{event_id}/cancel', token, app='Outlook Calendar',
                    body={'comment': comment})
        return _dump({'cancelled': True, 'event_id': args.get('event_id')})
    await graph('DELETE', f'/me/events/{event_id}', token, app='Outlook Calendar')
    return _dump({'deleted': True, 'event_id': args.get('event_id')})


_RESPONSES = {'accept': 'accept', 'accepted': 'accept', 'yes': 'accept', 'tentative': 'tentativelyAccept',
              'maybe': 'tentativelyAccept', 'decline': 'decline', 'declined': 'decline', 'no': 'decline'}


async def _respond_to_event(token: str, args: dict[str, Any]) -> str:
    event_id = _seg(args.get('event_id'), 'event_id')
    action = _RESPONSES.get(str(args.get('response') or '').strip().lower())
    if not action:
        raise NativeToolError('response must be accept, tentative or decline.')
    await graph('POST', f'/me/events/{event_id}/{action}', token, app='Outlook Calendar', body={
        'comment': str(args.get('comment') or ''), 'sendResponse': args.get('send_response', True) is not False})
    return _dump({'responded': action, 'event_id': args.get('event_id')})


_ZONE = {'time_zone': {'type': 'string', 'description': (
    'Time zone for times without an offset, e.g. "Europe/London" or "Pacific Standard Time". '
    "Defaults to the person's Outlook time zone.")}}
_EVENT = {'event_id': {'type': 'string', 'description': 'The event id (from list_events).'}}
_EVENT_EDIT = {
    'subject': {'type': 'string', 'description': 'Title of the event.'},
    'start': {'type': 'string', 'description': 'Start, ISO date and time (an offset or Z is respected).'},
    'end': {'type': 'string', 'description': 'End, ISO date and time. Defaults to an hour after start.'},
    'all_day': {'type': 'boolean', 'description': 'An all-day event (start and end are dates).'},
    'location': {'type': 'string', 'description': 'Where it is.'},
    'body': {'type': 'string', 'description': 'Description or agenda.'},
    'attendees': {**_LIST, 'description': 'Addresses to invite. Invitations are sent.'},
    'online_meeting': {'type': 'boolean', 'description': 'Add a Teams meeting link (work or school accounts).'},
    **_ZONE,
}

CALENDAR_TOOLS = (
    NativeTool(
        name='list_calendars',
        description='List the Outlook calendars the person has, with which one is the default.',
        input_schema=_schema({}, []),
        handler=_list_calendars,
        annotations={**_READS, 'title': 'List calendars'},
    ),
    NativeTool(
        name='list_events',
        description=('List Outlook calendar events between two times (recurring events are expanded), soonest '
                     'first. Defaults to the next 7 days. Times come back in the person\'s time zone.'),
        input_schema=_schema({
            'start': {'type': 'string', 'description': 'From, ISO date and time (UTC unless it has an offset).'},
            'end': {'type': 'string', 'description': 'Until, ISO date and time.'},
            'query': {'type': 'string', 'description': 'Only events whose title, place or organizer has this text.'},
            'calendar_id': {'type': 'string', 'description': 'A calendar id; empty means the default calendar.'},
            'limit': {'type': 'integer', 'description': 'At most this many (default 50).'},
            **_ZONE,
        }, []),
        handler=_list_events,
        annotations={**_READS, 'title': 'List events'},
    ),
    NativeTool(
        name='get_event',
        description='Read one Outlook calendar event in full: attendees and their answers, description, link.',
        input_schema=_schema({**_EVENT, **_ZONE}, ['event_id']),
        handler=_get_event,
        annotations={**_READS, 'title': 'Get event'},
    ),
    NativeTool(
        name='get_free_busy',
        description=('When people (the person included) are busy between two times, to find a meeting time. '
                     'Works for work or school accounts; personal Outlook.com accounts can only use list_events.'),
        input_schema=_schema({
            'people': {**_LIST, 'description': 'Email addresses to look up.'},
            'start': {'type': 'string', 'description': 'From, ISO date and time.'},
            'end': {'type': 'string', 'description': 'Until, ISO date and time.'},
            'interval_minutes': {'type': 'integer', 'description': 'Slot size in minutes (default 30).'},
            **_ZONE,
        }, ['people', 'start', 'end']),
        handler=_get_schedule,
        annotations={**_READS, 'title': 'Get free/busy'},
    ),
)

CALENDAR_EDIT_TOOLS = (
    NativeTool(
        name='create_event',
        description='Add an event to the Outlook calendar. With attendees, invitations are sent.',
        input_schema=_schema({**_EVENT_EDIT, 'calendar_id': {
            'type': 'string', 'description': 'A calendar id; empty means the default calendar.'}}, ['subject', 'start']),
        handler=_create_event,
        annotations={**_ASKS, 'title': 'Create event'},
    ),
    NativeTool(
        name='update_event',
        description='Change an Outlook calendar event. Only the fields given change; attendees get an update.',
        input_schema=_schema({**_EVENT, **_EVENT_EDIT}, ['event_id']),
        handler=_update_event,
        annotations={**_ASKS, 'title': 'Update event'},
    ),
    NativeTool(
        name='delete_event',
        description=('Delete an Outlook calendar event. For a meeting you organise, set cancel_for_attendees '
                     'to send them a cancellation.'),
        input_schema=_schema({
            **_EVENT,
            'cancel_for_attendees': {'type': 'boolean', 'description': 'Send attendees a cancellation.'},
            'comment': {'type': 'string', 'description': 'Message sent with the cancellation.'},
        }, ['event_id']),
        handler=_delete_event,
        annotations={**_ASKS, 'title': 'Delete event'},
    ),
    NativeTool(
        name='respond_to_event',
        description='Accept, tentatively accept or decline an Outlook meeting invitation.',
        input_schema=_schema({
            **_EVENT,
            'response': {'type': 'string', 'enum': ['accept', 'tentative', 'decline']},
            'comment': {'type': 'string', 'description': 'A note to the organizer.'},
            'send_response': {'type': 'boolean', 'description': 'Tell the organizer (default true).'},
        }, ['event_id', 'response']),
        handler=_respond_to_event,
        annotations={**_ASKS, 'title': 'Respond to event'},
    ),
)


# --- contacts -------------------------------------------------------------------

def _contact(c: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    phones = [*(c.get('businessPhones') or []), *(c.get('homePhones') or [])]
    if c.get('mobilePhone'):
        phones.insert(0, c['mobilePhone'])
    found = {
        'id': c.get('id'),
        'name': c.get('displayName') or ' '.join(x for x in (c.get('givenName'), c.get('surname')) if x),
        'emails': [str(e.get('address') or '') for e in c.get('emailAddresses') or [] if e.get('address')],
        'phones': phones,
        'company': c.get('companyName') or '',
        'job_title': c.get('jobTitle') or '',
    }
    if full:
        found['notes'] = str(c.get('personalNotes') or '')[:4000]
    return found


async def _search_contacts(token: str, args: dict[str, Any]) -> str:
    query = str(args.get('query') or '').strip().lower()
    limit = _limit(args, 25, 100)
    found: list[dict[str, Any]] = []
    path: str | None = '/me/contacts'
    params: Any = {'$top': 250, '$select': _CONTACT_FIELDS, '$orderby': 'displayName'}
    for _page in range(8):  # up to 2,000 contacts
        if not path:
            break
        data = await graph('GET', path, token, app='Outlook Contacts', params=params)
        for raw in data.get('value') or []:
            contact = _contact(raw)
            text = ' '.join([contact['name'], *contact['emails'], *contact['phones'], contact['company']]).lower()
            if not query or query in text:
                found.append(contact)
        if len(found) >= limit:
            break
        path, params = data.get('@odata.nextLink'), None
    return _dump({'contacts': found[:limit], 'more': len(found) > limit})


async def _get_contact(token: str, args: dict[str, Any]) -> str:
    contact_id = _seg(args.get('contact_id'), 'contact_id')
    data = await graph('GET', f'/me/contacts/{contact_id}', token, app='Outlook Contacts',
                       params={'$select': _CONTACT_FIELDS})
    return _dump(_contact(data, full=True))


def _contact_fields(args: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    names = {'given_name': 'givenName', 'surname': 'surname', 'company': 'companyName',
             'job_title': 'jobTitle', 'notes': 'personalNotes', 'mobile_phone': 'mobilePhone'}
    for key, graph_key in names.items():
        if key in args:
            fields[graph_key] = str(args[key] or '')
    if 'emails' in args:
        fields['emailAddresses'] = [{'address': str(e).strip()} for e in args['emails'] or [] if str(e).strip()]
    if 'business_phones' in args:
        fields['businessPhones'] = [str(p) for p in args['business_phones'] or []]
    return fields


def _display_name(given: Any, surname: Any) -> str:
    return ' '.join(str(x) for x in (given, surname) if x)


async def _create_contact(token: str, args: dict[str, Any]) -> str:
    fields = _contact_fields(args)
    if not (fields.get('givenName') or fields.get('surname') or fields.get('emailAddresses')):
        raise NativeToolError('Give at least a name or an email address.')
    if fields.get('givenName') or fields.get('surname'):
        fields['displayName'] = _display_name(fields.get('givenName'), fields.get('surname'))
    data = await graph('POST', '/me/contacts', token, app='Outlook Contacts', body=fields)
    return _dump({'created': True, **_contact(data)})


async def _update_contact(token: str, args: dict[str, Any]) -> str:
    contact_id = _seg(args.get('contact_id'), 'contact_id')
    fields = _contact_fields(args)
    if not fields:
        raise NativeToolError('Say what to change.')
    if 'givenName' in fields or 'surname' in fields:
        # Keep the part of the name that isn't changing in the display name.
        current = await graph('GET', f'/me/contacts/{contact_id}', token, app='Outlook Contacts',
                              params={'$select': 'givenName,surname'})
        fields['displayName'] = _display_name(fields.get('givenName', current.get('givenName')),
                                              fields.get('surname', current.get('surname')))
    data = await graph('PATCH', f'/me/contacts/{contact_id}', token, app='Outlook Contacts', body=fields)
    return _dump({'updated': True, **_contact(data)})


async def _delete_contact(token: str, args: dict[str, Any]) -> str:
    contact_id = _seg(args.get('contact_id'), 'contact_id')
    await graph('DELETE', f'/me/contacts/{contact_id}', token, app='Outlook Contacts')
    return _dump({'deleted': True, 'contact_id': args.get('contact_id')})


_CONTACT_ID = {'contact_id': {'type': 'string', 'description': 'The contact id (from search_contacts).'}}
_CONTACT_EDIT = {
    'given_name': {'type': 'string'}, 'surname': {'type': 'string'},
    'emails': {**_LIST, 'description': 'Email addresses (replaces the current ones).'},
    'mobile_phone': {'type': 'string'},
    'business_phones': {**_LIST, 'description': 'Work phone numbers.'},
    'company': {'type': 'string'}, 'job_title': {'type': 'string'}, 'notes': {'type': 'string'},
}

CONTACT_TOOLS = (
    NativeTool(
        name='search_contacts',
        description='Find people in the Outlook contacts by name, email, phone or company. Empty lists them all.',
        input_schema=_schema({
            'query': {'type': 'string', 'description': 'Text to look for.'},
            'limit': {'type': 'integer', 'description': 'At most this many (default 25).'},
        }, []),
        handler=_search_contacts,
        annotations={**_READS, 'title': 'Search contacts'},
    ),
    NativeTool(
        name='get_contact',
        description='Read one Outlook contact in full, notes included.',
        input_schema=_schema(_CONTACT_ID, ['contact_id']),
        handler=_get_contact,
        annotations={**_READS, 'title': 'Get contact'},
    ),
)

CONTACT_EDIT_TOOLS = (
    NativeTool(
        name='create_contact',
        description='Add a contact to Outlook.',
        input_schema=_schema(_CONTACT_EDIT, []),
        handler=_create_contact,
        annotations={**_ASKS, 'title': 'Create contact'},
    ),
    NativeTool(
        name='update_contact',
        description='Change an Outlook contact. Only the fields given change.',
        input_schema=_schema({**_CONTACT_ID, **_CONTACT_EDIT}, ['contact_id']),
        handler=_update_contact,
        annotations={**_ASKS, 'title': 'Update contact'},
    ),
    NativeTool(
        name='delete_contact',
        description='Delete an Outlook contact.',
        input_schema=_schema(_CONTACT_ID, ['contact_id']),
        handler=_delete_contact,
        annotations={**_ASKS, 'title': 'Delete contact'},
    ),
)

APP_TOOLS = {MAIL_APP: MAIL_TOOLS, CALENDAR_APP: CALENDAR_TOOLS, CONTACTS_APP: CONTACT_TOOLS}
OPTION_TOOLS = {
    (MAIL_APP, 'send'): MAIL_SEND_TOOLS,
    (CALENDAR_APP, 'edit'): CALENDAR_EDIT_TOOLS,
    (CONTACTS_APP, 'edit'): CONTACT_EDIT_TOOLS,
}


async def check(token: str) -> str:
    """Who the sign-in belongs to (proves Graph answers). Raises NativeToolError."""
    me = await graph('GET', '/me', token, params={'$select': 'mail,userPrincipalName,displayName'})
    return str(me.get('mail') or me.get('userPrincipalName') or me.get('displayName') or '')


# --- for triggers, the assistant and calendar calls ------------------------------

CURSOR_PREFIX = 'outlook:'
NEW_MAIL_PAGE = 50
MAX_MESSAGES = 10


def _stamp(value: Any) -> str:
    """A Graph time as UTC ISO with a Z, seconds only."""
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00').split('.')[0].replace('+00:00', ''))
    except ValueError:
        return ''
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


def _matches(mail: dict[str, str], match: str) -> bool:
    match = match.strip().lower()
    return not match or match in mail['from'].lower() or match in mail['subject'].lower()


def _moment(value: Any) -> datetime | None:
    """A Graph time (any number of fractional digits) as an aware UTC datetime."""
    text = str(value or '').strip().replace('Z', '+00:00')
    if not text:
        return None
    head, _, rest = text.partition('.')
    if rest:
        digits = ''.join(c for c in rest if c.isdigit())
        zone = rest[len(digits):]
        text = f'{head}.{(digits + "000000")[:6]}{zone}'
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


async def new_mail(token: str, cursor: str | None, match: str = '',
                   now: datetime | None = None) -> tuple[str, list[dict[str, str]], int]:
    """What arrived in the Outlook inbox since ``cursor`` (Gmail's ``new_mail`` shape).

    The cursor is the newest receive time seen. With no cursor (or a Gmail
    one) only the starting point is returned, so mail already there never
    starts a run.
    """
    now = now or datetime.now(UTC)
    if not cursor or not cursor.startswith(CURSOR_PREFIX):
        return CURSOR_PREFIX + now.strftime('%Y-%m-%dT%H:%M:%SZ'), [], 0
    since = cursor[len(CURSOR_PREFIX):]
    since_at = _moment(since)
    if since_at is None:
        return CURSOR_PREFIX + now.strftime('%Y-%m-%dT%H:%M:%SZ'), [], 0
    try:
        data = await graph('GET', '/me/mailFolders/inbox/messages', token, params={
            '$filter': f'receivedDateTime gt {since}',
            '$orderby': 'receivedDateTime desc',
            '$top': NEW_MAIL_PAGE,
            '$select': 'id,conversationId,subject,from,receivedDateTime,internetMessageId,bodyPreview',
        })
    except NativeToolError as exc:
        from cognitrix.tasks.mail_triggers import MailCheckError

        raise MailCheckError(str(exc)) from None
    messages = data.get('value') or []
    # The cursor keeps Graph's own receive time, every digit of it, and mail
    # at or before it is dropped here too: a message is never read twice.
    latest, latest_at = since, since_at
    mails: list[dict[str, str]] = []
    for message in messages:
        raw = str(message.get('receivedDateTime') or '')
        received_at = _moment(raw)
        if received_at is None or received_at <= since_at:
            continue
        if received_at > latest_at:
            latest, latest_at = raw, received_at
        mail = {
            'id': str(message.get('id') or ''),
            'thread_id': str(message.get('conversationId') or ''),
            'from': _address(message.get('from'))[:300],
            'subject': str(message.get('subject') or '')[:300],
            'date': _stamp(raw),
            'message_id': str(message.get('internetMessageId') or '')[:300],
            'snippet': str(message.get('bodyPreview') or '')[:300],
        }
        if _matches(mail, match):
            mails.append(mail)
    mails.reverse()  # oldest first, like Gmail's history
    more = max(0, len(mails) - MAX_MESSAGES) + (1 if data.get('@odata.nextLink') else 0)
    return CURSOR_PREFIX + latest, mails[:MAX_MESSAGES], more


def google_shaped(event: dict[str, Any]) -> dict[str, Any]:
    """An Outlook event in the shape the calendar features read from Google Calendar."""
    def when(stamp: Any) -> dict[str, str]:
        stamp = stamp or {}
        if event.get('isAllDay'):
            return {'date': str(stamp.get('dateTime') or '')[:10]}
        value = _stamp(stamp.get('dateTime'))
        return {'dateTime': value} if value else {}

    join = ((event.get('onlineMeeting') or {}).get('joinUrl') or event.get('onlineMeetingUrl') or '')
    organizer = (event.get('organizer') or {}).get('emailAddress') or {}
    response = (event.get('responseStatus') or {}).get('response') or ''
    return {
        'id': event.get('id'),
        'recurringEventId': event.get('seriesMasterId') or '',
        'summary': event.get('subject') or '',
        'status': 'cancelled' if event.get('isCancelled') else 'confirmed',
        'start': when(event.get('start')),
        'end': when(event.get('end')),
        'conferenceData': {'entryPoints': [{'entryPointType': 'video', 'uri': join}]} if join else {},
        'location': (event.get('location') or {}).get('displayName') or '',
        'description': str(event.get('bodyPreview') or ''),
        'organizer': {'displayName': organizer.get('name') or '', 'email': organizer.get('address') or '',
                      'self': bool(event.get('isOrganizer'))},
        'attendees': [{'self': True, 'responseStatus': 'declined'}] if response == 'declined' else [],
    }


async def upcoming_events(token: str, start: datetime, hours: int, most: int = 50) -> list[dict[str, Any]]:
    """Events from ``start`` (naive UTC) for ``hours``, Google-shaped. Raises NativeToolError."""
    end = start + timedelta(hours=hours)
    data = await graph('GET', '/me/calendarView', token, app='Outlook Calendar', params={
        'startDateTime': start.strftime('%Y-%m-%dT%H:%M:%S'),
        'endDateTime': end.strftime('%Y-%m-%dT%H:%M:%S'),
        '$orderby': 'start/dateTime', '$top': most, '$select': _EVENT_FIELDS,
    }, prefer=['outlook.timezone="UTC"'])
    return [google_shaped(e) for e in data.get('value') or [] if isinstance(e, dict)]


async def event_for_meeting(token: str, event_id: str) -> dict[str, Any] | None:
    """One event's title, description and invitees, Google-shaped, for a meeting's background."""
    try:
        event = await graph('GET', f'/me/events/{_seg(event_id, "event_id")}', token, app='Outlook Calendar',
                            params={'$select': 'subject,body,attendees'}, prefer=[_TEXT_BODY])
    except NativeToolError:
        return None
    return {
        'summary': event.get('subject') or '',
        'description': str((event.get('body') or {}).get('content') or ''),
        'attendees': [{
            'displayName': (a.get('emailAddress') or {}).get('name') or '',
            'email': (a.get('emailAddress') or {}).get('address') or '',
            'resource': a.get('type') == 'resource',
        } for a in event.get('attendees') or []],
    }
