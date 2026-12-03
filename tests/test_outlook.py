"""Outlook mail, calendar and contacts: a built-in connected app over Microsoft Graph.

- Signs in through the server's Microsoft Entra app (the ``microsoft``
  provider), on the shared sign-in callback, with offline access.
- No MCP server: the tools are built in, listed and called through
  ``cognitrix/mcp/apps.py`` like any app's, and options (send, edit) unlock
  more of them once the sign-in covers their scopes.
- New-mail triggers and calendar features read Outlook too.
"""
import json
import time
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from tests import test_connected_apps as _apps
from tests.test_connected_apps import Web, _ctx, _people, _request, form

db = _apps.db  # the same database fixture

GRAPH = 'https://graph.microsoft.com/v1.0'
TOKEN_URL = 'https://login.microsoftonline.com/common/oauth2/v2.0/token'


class NoMcp:
    """An MCP client that fails the test if anything tries to use it."""

    tool_annotations: dict = {}

    def is_connected(self, key):
        return False

    async def connect_to_server(self, config, **_):
        raise AssertionError('Outlook has no MCP server to connect to')

    async def list_tools(self, key):
        raise AssertionError('Outlook has no MCP server to list')

    async def call_tool(self, key, name, args):
        raise AssertionError('Outlook has no MCP server to call')

    async def disconnect_from_server(self, key):
        return True


def _microsoft(monkeypatch):
    monkeypatch.setenv('MICROSOFT_CLIENT_ID', 'ms-id')
    monkeypatch.setenv('MICROSOFT_CLIENT_SECRET', 'ms-secret')


async def _connected(member, app_id='outlook-mail', scope='Mail.ReadWrite User.Read', options=()):
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer

    await MCPServer(name=app_id.replace('-', '_'), owner_id=str(member.id), url=f'{GRAPH}', options=list(options),
                    auth_type='oauth', catalog_id=app_id, status='connected', account='bob@outlook.com').save()
    row = await MCPServer.find_one({'catalog_id': app_id})
    await MCPServer.update_one({'id': row.id}, {'oauth': oauth._seal({
        'provider': 'microsoft',
        'tokens': {'access_token': 'ms.token', 'refresh_token': 'r', 'expires_at': time.time() + 3000,
                   'scope': scope},
    })})
    return await MCPServer.get(row.id)


async def test_outlook_needs_the_servers_microsoft_app(db, monkeypatch):
    from cognitrix.api.routes import connected_apps
    from cognitrix.mcp import catalog

    admin, member = await _people()
    listing = await connected_apps.list_apps(_request(), _ctx(member))
    outlook = next(a for a in listing['apps'] if a['id'] == 'outlook-mail')
    assert outlook['available'] is False and outlook['provider'] == 'microsoft'
    assert 'MICROSOFT_CLIENT_ID' in outlook['setup']
    assert {a['id'] for a in listing['apps']} >= {'outlook-mail', 'outlook-calendar', 'outlook-contacts'}
    assert all(catalog.get(i).native for i in ('outlook-mail', 'outlook-calendar', 'outlook-contacts'))

    _microsoft(monkeypatch)
    listing = await connected_apps.list_apps(_request(), _ctx(admin))
    assert next(a for a in listing['apps'] if a['id'] == 'outlook-mail')['available'] is True
    assert listing['callback_urls']['microsoft'] == 'http://127.0.0.1:48210/api/v1/auth/oauth/microsoft/callback'


async def test_connect_outlook_end_to_end(db, monkeypatch):
    from cognitrix.api.routes import connected_apps
    from cognitrix.api.routes import oauth as signin_routes
    from cognitrix.models.mcp_server import MCPServer

    _microsoft(monkeypatch)
    _, member = await _people()
    web = Web(monkeypatch)

    def token(request):
        body = form(request)
        assert body['grant_type'] == 'authorization_code' and body['code'] == 'ms-code'
        assert body['client_secret'] == 'ms-secret' and body['code_verifier']
        return httpx.Response(200, json={
            'access_token': 'ms.first', 'refresh_token': 'ms.refresh', 'expires_in': 3600,
            'scope': 'https://graph.microsoft.com/Mail.ReadWrite https://graph.microsoft.com/User.Read openid email'})

    web.on('POST', TOKEN_URL, token)
    web.on('GET', f'{GRAPH}/me', lambda r: httpx.Response(200, json={'userPrincipalName': 'bob@outlook.com'}))

    started = await connected_apps.connect_app('outlook-mail', _request(), _ctx(member))
    url = urlparse(started['authorize_url'])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert url.netloc == 'login.microsoftonline.com' and url.path == '/common/oauth2/v2.0/authorize'
    assert query['redirect_uri'] == 'http://127.0.0.1:48210/api/v1/auth/oauth/microsoft/callback'
    assert {'Mail.ReadWrite', 'offline_access', 'User.Read'} <= set(query['scope'].split())
    assert 'Mail.Send' not in query['scope'].split()
    assert query['prompt'] == 'select_account' and query['code_challenge_method'] == 'S256'

    page = await signin_routes.callback('microsoft', _request(), code='ms-code', state=query['state'])
    assert b'Outlook is connected' in page.body
    row = await MCPServer.find_one({'catalog_id': 'outlook-mail'})
    assert row.status == 'connected' and row.account == 'bob@outlook.com'

    # Turning on "Send email" needs a new sign-in that asks for Mail.Send.
    conn = await connected_apps.set_app_options('outlook-mail', connected_apps.OptionsBody(options=['send']),
                                                _ctx(member))
    assert conn['pending_options'] == ['send']
    again = await connected_apps.connect_app('outlook-mail', _request(), _ctx(member))
    scope = parse_qs(urlparse(again['authorize_url']).query)['scope'][0].split()
    assert 'Mail.Send' in scope
    assert 'login_hint=bob%40outlook.com' in again['authorize_url']


async def test_outlook_tools_are_built_in_and_options_unlock_more(db, monkeypatch):
    from cognitrix.mcp import apps, registry

    _, member = await _people()
    web = Web(monkeypatch)
    seen = []

    def messages(request):
        seen.append(request)
        assert request.headers['Authorization'] == 'Bearer ms.token'
        return httpx.Response(200, json={'value': [{
            'id': 'm1', 'conversationId': 'c1', 'subject': 'Invoice',
            'from': {'emailAddress': {'name': 'Ann', 'address': 'ann@example.com'}},
            'receivedDateTime': '2026-12-02T10:00:00Z', 'isRead': False, 'bodyPreview': 'Please pay',
        }]})

    web.on('GET', f'{GRAPH}/me/messages', messages)
    web.on('POST', f'{GRAPH}/me/sendMail', lambda r: httpx.Response(202))

    row = await _connected(member)
    config = registry.config_from_row(row)
    client = NoMcp()
    assert await registry.prepare(client, config) is None

    names = {t['name'] for t in await apps.list_tools(client, config, strict=True)}
    assert {'search_mail', 'read_message', 'create_draft', 'move_message'} <= names
    assert 'send_email' not in names
    assert (await apps.annotations(client, config, 'search_mail'))['readOnlyHint'] is True
    assert (await apps.annotations(client, config, 'move_message'))['destructiveHint'] is True

    found = json.loads(await apps.call_tool(client, config, 'search_mail', {'query': 'invoice', 'unread_only': True}))
    assert found['messages'][0]['from'] == 'Ann <ann@example.com>'
    assert seen[0].url.params['$search'] == '"invoice isread:false"'

    refused = await apps.call_tool(client, config, 'send_email', {'to': ['x@example.com'], 'subject': 's', 'body': 'b'})
    assert refused.startswith('Error: send_email needs "Send email"')

    # Turned on and granted (Microsoft names scopes with the Graph prefix).
    row = await _connected_again(row, scope='https://graph.microsoft.com/Mail.ReadWrite https://graph.microsoft.com/mail.send',
                                 options=['send'])
    names = {t['name'] for t in await apps.list_tools(client, registry.config_from_row(row))}
    assert {'send_email', 'reply_to_message', 'send_draft'} <= names
    sent = json.loads(await apps.call_tool(client, registry.config_from_row(row), 'send_email',
                                           {'to': ['x@example.com'], 'subject': 's', 'body': 'b'}))
    assert sent == {'sent': True}
    body = json.loads(web.calls[-1][2].content)
    assert body['message']['toRecipients'] == [{'emailAddress': {'address': 'x@example.com'}}]


async def _connected_again(row, *, scope, options):
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer

    data = oauth.load(row)
    data['tokens']['scope'] = scope
    await MCPServer.update_one({'id': row.id}, {'oauth': oauth._seal(data), 'options': options})
    return await MCPServer.get(row.id)


async def test_a_lapsed_outlook_sign_in_asks_to_reconnect(db, monkeypatch):
    from cognitrix.mcp import registry
    from cognitrix.models.mcp_server import MCPServer

    _, member = await _people()
    row = await _connected(member)
    await MCPServer.update_one({'id': row.id}, {'status': 'needs_reauth'})
    config = registry.config_from_row(await MCPServer.get(row.id))
    problem = await registry.prepare(NoMcp(), config)
    assert problem.startswith(registry.SIGN_IN_NEEDED)


async def test_outlook_new_mail_starts_from_now_then_reads_what_arrived(monkeypatch):
    from cognitrix.mcp import outlook

    web = Web(monkeypatch)
    asked = []

    def inbox(request):
        asked.append(request.url.params['$filter'])
        return httpx.Response(200, json={'value': [
            {'id': 'm2', 'conversationId': 'c2', 'subject': 'Second', 'receivedDateTime': '2026-12-02T10:05:00Z',
             'from': {'emailAddress': {'address': 'b@example.com'}}, 'bodyPreview': 'two'},
            {'id': 'm1', 'conversationId': 'c1', 'subject': 'First', 'receivedDateTime': '2026-12-02T10:01:00Z',
             'from': {'emailAddress': {'address': 'a@example.com'}}, 'bodyPreview': 'one'},
        ]})

    web.on('GET', f'{GRAPH}/me/mailFolders/inbox/messages', inbox)
    now = datetime(2026, 12, 2, 10, 0, 0)
    cursor, mails, more = await outlook.new_mail('tok', None, now=now)
    assert cursor == 'outlook:2026-12-02T10:00:00Z' and mails == [] and not asked

    # A Gmail history id is not an Outlook cursor: start again from now.
    cursor2, mails, _ = await outlook.new_mail('tok', '12345', now=now)
    assert cursor2 == cursor and mails == []

    cursor, mails, more = await outlook.new_mail('tok', cursor)
    assert asked == ['receivedDateTime gt 2026-12-02T10:00:00Z']
    assert [m['subject'] for m in mails] == ['First', 'Second'] and more == 0
    assert cursor == 'outlook:2026-12-02T10:05:00Z'

    _, only, _ = await outlook.new_mail('tok', 'outlook:2026-12-02T10:00:00Z', match='b@example')
    assert [m['id'] for m in only] == ['m2']


async def test_outlook_events_read_like_google_calendar(monkeypatch):
    from cognitrix.meetings import calendar_calls as cc

    web = Web(monkeypatch)

    def view(request):
        assert request.headers['Prefer'] == 'outlook.timezone="UTC"'
        return httpx.Response(200, json={'value': [{
            'id': 'e1', 'subject': 'Standup', 'isCancelled': False, 'isOrganizer': False,
            'start': {'dateTime': '2026-12-02T10:00:00.0000000', 'timeZone': 'UTC'},
            'end': {'dateTime': '2026-12-02T10:30:00.0000000', 'timeZone': 'UTC'},
            'onlineMeeting': {'joinUrl': 'https://teams.microsoft.com/l/meetup-join/abc'},
            'organizer': {'emailAddress': {'name': 'Ann', 'address': 'ann@example.com'}},
            'responseStatus': {'response': 'accepted'}, 'location': {'displayName': ''},
        }, {
            'id': 'e2', 'subject': 'Declined', 'isCancelled': False,
            'start': {'dateTime': '2026-12-02T11:00:00.0000000'}, 'end': {'dateTime': '2026-12-02T12:00:00.0000000'},
            'onlineMeeting': {'joinUrl': 'https://teams.microsoft.com/l/meetup-join/def'},
            'responseStatus': {'response': 'declined'},
        }]})

    web.on('GET', f'{GRAPH}/me/calendarView', view)
    events = await cc.upcoming_events('tok', datetime(2026, 12, 2, 9), app=cc.OUTLOOK_CALENDAR_APP)
    calls = [c for c in (cc.to_call(e) for e in events) if c]
    assert [c['event_id'] for c in calls] == ['e1']
    assert calls[0]['starts_at'].startswith('2026-12-02') and calls[0]['platform'] == 'teams'
    assert calls[0]['organizer'] == 'Ann'


async def test_mail_triggers_and_calendar_find_outlook(db, monkeypatch):
    from cognitrix.meetings import calendar_calls as cc
    from cognitrix.tasks import mail_triggers

    _, member = await _people()
    mail = await _connected(member)
    cal = await _connected(member, 'outlook-calendar', 'Calendars.Read')
    assert str((await mail_triggers.mail_connection(str(member.id))).id) == str(mail.id)
    assert mail_triggers.label(mail) == 'Outlook'
    assert str((await cc.calendar_connection(str(member.id))).id) == str(cal.id)
    assert cc.calendar_label(cal) == 'Outlook Calendar'


async def test_microsoft_setup_guide_and_check(db, monkeypatch):
    from cognitrix.mcp import setup

    guide = setup.describe('microsoft', 'https://cog.example.com')
    assert guide['redirect_uri'] == 'https://cog.example.com/api/v1/auth/oauth/microsoft/callback'
    text = json.dumps(guide['steps'])
    assert 'personal Microsoft accounts' in text and 'Mail.Send' in text and 'Calendars.ReadWrite' in text
    assert setup.describe('microsoft', 'http://cog.internal:8000')['redirect_problem']

    _microsoft(monkeypatch)
    web = Web(monkeypatch)
    web.on('POST', TOKEN_URL, lambda r: httpx.Response(400, json={'error': 'invalid_grant'}))
    result = await setup.check_provider('microsoft', 'https://cog.example.com')
    assert result['ok'] is True
    web.on('POST', TOKEN_URL, lambda r: httpx.Response(401, json={'error': 'invalid_client'}))
    result = await setup.check_provider('microsoft', 'https://cog.example.com')
    assert result['ok'] is False


@pytest.mark.parametrize('value, expected', [
    ('2026-12-03T14:00:00Z', {'dateTime': '2026-12-03T14:00:00', 'timeZone': 'UTC'}),
    ('2026-12-03T14:00:00+01:00', {'dateTime': '2026-12-03T13:00:00', 'timeZone': 'UTC'}),
    ('2026-12-03T14:00:00', {'dateTime': '2026-12-03T14:00:00', 'timeZone': 'Europe/London'}),
])
def test_event_times(value, expected):
    from cognitrix.mcp import outlook

    assert outlook._when(value, 'Europe/London', 'start') == expected


async def test_new_mail_cursor_keeps_fractional_seconds(monkeypatch):
    from cognitrix.mcp import outlook

    web = Web(monkeypatch)
    asked = []
    late = {'id': 'm1', 'subject': 'Late', 'receivedDateTime': '2026-12-02T10:05:00.1234567Z',
            'from': {'emailAddress': {'address': 'a@example.com'}}}

    def inbox(request):
        asked.append(request.url.params['$filter'])
        return httpx.Response(200, json={'value': [late]})

    web.on('GET', f'{GRAPH}/me/mailFolders/inbox/messages', inbox)
    cursor, mails, _ = await outlook.new_mail('tok', 'outlook:2026-12-02T10:00:00Z')
    assert [m['id'] for m in mails] == ['m1']
    assert cursor == 'outlook:2026-12-02T10:05:00.1234567Z'
    # Even if Graph hands the same message back, it is not read twice.
    again, mails, _ = await outlook.new_mail('tok', cursor)
    assert mails == [] and again == cursor
    assert asked[-1] == 'receivedDateTime gt 2026-12-02T10:05:00.1234567Z'


async def test_changing_one_part_of_a_contact_name_keeps_the_other(monkeypatch):
    from cognitrix.mcp import outlook

    web = Web(monkeypatch)
    web.on('GET', f'{GRAPH}/me/contacts/c1',
           lambda r: httpx.Response(200, json={'givenName': 'Alice', 'surname': 'Smith'}))
    web.on('PATCH', f'{GRAPH}/me/contacts/c1', lambda r: httpx.Response(200, json={'id': 'c1', **json.loads(r.content)}))
    await outlook._update_contact('tok', {'contact_id': 'c1', 'surname': 'Jones'})
    sent = json.loads(web.calls[-1][2].content)
    assert sent == {'surname': 'Jones', 'displayName': 'Alice Jones'}
