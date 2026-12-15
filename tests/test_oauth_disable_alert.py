"""OAuth reauth Inbox alerts include the server id so the person can disable it inline."""
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'oauth_disable.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    return db_file


async def test_mark_needs_reauth_includes_server_id_in_notification_link(db, monkeypatch):
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.tasks.automation import AgentNotification

    disconnected = []

    async def fake_disconnect(server_id: str) -> None:
        disconnected.append(server_id)

    monkeypatch.setattr(oauth, '_disconnect', fake_disconnect)

    row = MCPServer(
        name='google_calendar',
        owner_id='user-1',
        catalog_id='google-calendar',
        auth_type='oauth',
        status='connected',
        enabled=True,
    )
    await row.save()

    await oauth.mark_needs_reauth(row, reason='revoked')

    saved = await MCPServer.get(row.id)
    assert saved.status == 'needs_reauth'
    assert disconnected == [str(row.id)]

    alerts = await AgentNotification.find({'user_id': 'user-1'})
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.title == 'Reconnect Google Calendar'
    assert 'revoked' in alert.message
    parsed = urlparse(alert.link)
    assert parsed.path == oauth.APPS_PAGE
    assert parse_qs(parsed.query) == {'server': [str(row.id)]}

    # Calling again when already needs_reauth does not send a duplicate alert.
    await oauth.mark_needs_reauth(saved)
    assert len(await AgentNotification.find({'user_id': 'user-1'})) == 1


async def test_mark_needs_reauth_quotes_special_characters_in_server_id(db, monkeypatch):
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.tasks.automation import AgentNotification

    updated = []

    async def fake_update(query, fields):
        updated.append((query, fields))
        return 1

    async def fake_disconnect(_server_id: str) -> None:
        return None

    monkeypatch.setattr(MCPServer, 'update_one', fake_update)
    monkeypatch.setattr(oauth, '_disconnect', fake_disconnect)

    special_id = 'srv/a&b=1 2'
    row = SimpleNamespace(
        id=special_id,
        owner_id='user-2',
        catalog_id=None,
        name='Custom App',
        status='connected',
    )

    async def fake_get(_id):
        return row

    monkeypatch.setattr(MCPServer, 'get', fake_get)

    await oauth.mark_needs_reauth(row)

    assert updated == [({'id': special_id, 'enabled': True, 'status': 'connected'}, {'status': 'needs_reauth'})]
    alerts = await AgentNotification.find({'user_id': 'user-2'})
    assert len(alerts) == 1
    assert alerts[0].link == '/settings/apps?server=srv%2Fa%26b%3D1%202'
    assert parse_qs(urlparse(alerts[0].link).query) == {'server': [special_id]}


async def test_mark_needs_reauth_and_access_token_bail_when_row_disabled_in_db(db, monkeypatch):
    import json
    import time

    from cognitrix.common.secret_box import seal
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.tasks.automation import AgentNotification

    disconnected = []
    monkeypatch.setattr(oauth, '_disconnect', lambda sid: disconnected.append(sid) or _noop())

    async def _noop():
        return None

    row = MCPServer(
        name='gmail_disabled',
        owner_id='user-3',
        catalog_id='gmail',
        auth_type='oauth',
        status='connected',
        enabled=True,
        oauth=seal(json.dumps({
            'provider': 'google',
            'tokens': {'access_token': 'tok-1', 'refresh_token': 'ref-1', 'expires_at': time.time() - 60},
        })),
    )
    await row.save()

    # Disable in DB while caller still holds the stale enabled=True copy.
    await MCPServer.update_one({'id': row.id}, {'enabled': False})

    await oauth.mark_needs_reauth(row, reason='revoked')
    reloaded = await MCPServer.get(row.id)
    assert reloaded.status == 'connected'
    assert disconnected == []
    assert await AgentNotification.find({'user_id': 'user-3'}) == []

    refreshed = []

    async def fail_refresh(*_a, **_kw):
        refreshed.append(True)
        raise AssertionError('should not refresh disabled server')

    monkeypatch.setattr(oauth, '_refresh', fail_refresh)
    with pytest.raises(oauth.ReconnectNeeded) as exc_info:
        await oauth.access_token(row)
    assert exc_info.value.reason == 'disabled'
    assert refreshed == []
    assert await AgentNotification.find({'user_id': 'user-3'}) == []


async def test_background_pollers_skip_disabled_oauth_connections(db):
    from cognitrix.meetings.calendar_calls import calendar_connection
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.tasks.mail_triggers import mail_connection
    from cognitrix.tasks.pr_watch import github_connection

    cal = MCPServer(
        name='gcal', owner_id='user-4', catalog_id='google-calendar',
        auth_type='oauth', status='connected', enabled=False,
    )
    mail = MCPServer(
        name='gmail', owner_id='user-4', catalog_id='gmail',
        auth_type='oauth', status='connected', enabled=False,
    )
    gh = MCPServer(
        name='github', owner_id='user-4', catalog_id='github',
        auth_type='oauth', status='connected', enabled=False,
    )
    await cal.save()
    await mail.save()
    await gh.save()

    assert await calendar_connection('user-4') is None
    assert await mail_connection('user-4') is None
    assert await github_connection('user-4') is None

    # Enabling them makes each poller find them again.
    await MCPServer.update_one({'id': cal.id}, {'enabled': True})
    await MCPServer.update_one({'id': mail.id}, {'enabled': True})
    await MCPServer.update_one({'id': gh.id}, {'enabled': True})

    assert (await calendar_connection('user-4')).id == cal.id
    assert (await mail_connection('user-4')).id == mail.id
    assert (await github_connection('user-4')).id == gh.id


async def _oauth_row(owner: str, *, stale: bool = True, **fields):
    import json
    import time

    from cognitrix.common.secret_box import seal
    from cognitrix.models.mcp_server import MCPServer

    expires = time.time() - 60 if stale else time.time() + 3600
    fields = {'name': f'gmail_{owner}', **fields}
    row = MCPServer(
        owner_id=owner, catalog_id='gmail', auth_type='oauth', status='connected', enabled=True,
        oauth=seal(json.dumps({'provider': 'google', 'tokens': {
            'access_token': 'tok-1', 'refresh_token': 'ref-1', 'expires_at': expires}})),
        **fields,
    )
    await row.save()
    return row


async def test_deleted_row_is_never_resurrected_marked_or_refreshed(db, monkeypatch):
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.tasks.automation import AgentNotification

    async def boom(*_a, **_kw):
        raise AssertionError('must not touch a deleted server')

    monkeypatch.setattr(oauth, '_disconnect', boom)
    monkeypatch.setattr(oauth, '_refresh', boom)
    row = await _oauth_row('user-del')
    await MCPServer.delete_many({'id': row.id})

    await oauth.mark_needs_reauth(row, reason='revoked')
    assert await AgentNotification.find({'user_id': 'user-del'}) == []
    assert await MCPServer.get(row.id) is None

    with pytest.raises(oauth.ReconnectNeeded) as exc_info:
        await oauth.access_token(row)
    assert exc_info.value.reason == 'disabled'


async def test_access_token_stops_when_row_deleted_inside_refresh_lock(db, monkeypatch):
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer

    row = await _oauth_row('user-mid')
    real_get = MCPServer.get
    calls = []

    async def get_then_gone(server_id):
        calls.append(server_id)
        return await real_get(server_id) if len(calls) == 1 else None

    async def boom(*_a, **_kw):
        raise AssertionError('must not refresh a deleted server')

    monkeypatch.setattr(MCPServer, 'get', get_then_gone)
    monkeypatch.setattr(oauth, '_refresh', boom)
    with pytest.raises(oauth.ReconnectNeeded) as exc_info:
        await oauth.access_token(row)
    assert exc_info.value.reason == 'disabled'


async def test_access_token_failed_refresh_does_not_mark_row_deleted_meanwhile(db, monkeypatch):
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer

    row = await _oauth_row('user-mid2')
    marked = []

    async def refuse(fresh, _data):
        await MCPServer.delete_many({'id': fresh.id})
        raise oauth.ReconnectNeeded(oauth.app_name(fresh))

    async def record(r, reason='expired'):
        marked.append(r)

    monkeypatch.setattr(oauth, '_refresh', refuse)
    monkeypatch.setattr(oauth, 'mark_needs_reauth', record)
    with pytest.raises(oauth.ReconnectNeeded) as exc_info:
        await oauth.access_token(row)
    assert exc_info.value.reason == 'disabled'
    assert marked == []


async def test_concurrent_mark_needs_reauth_alerts_once(db, monkeypatch):
    import asyncio

    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.tasks.automation import AgentNotification

    disconnected = []

    async def fake_disconnect(server_id):
        disconnected.append(server_id)

    monkeypatch.setattr(oauth, '_disconnect', fake_disconnect)
    row = await _oauth_row('user-cas')
    # Both callers read the row as connected before either writes.
    stale = await MCPServer.get(row.id)

    async def stale_get(_id):
        return stale

    monkeypatch.setattr(MCPServer, 'get', stale_get)
    await asyncio.gather(oauth.mark_needs_reauth(row), oauth.mark_needs_reauth(row))

    assert len(await AgentNotification.find({'user_id': 'user-cas'})) == 1
    assert disconnected == [str(row.id)]


async def test_mark_needs_reauth_loses_to_concurrent_disable(db, monkeypatch):
    from cognitrix.mcp import oauth
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.tasks.automation import AgentNotification

    async def boom(*_a):
        raise AssertionError('must not disconnect')

    monkeypatch.setattr(oauth, '_disconnect', boom)
    row = await _oauth_row('user-race')
    stale = await MCPServer.get(row.id)  # read while still enabled
    await MCPServer.update_one({'id': row.id}, {'enabled': False})
    real_get = MCPServer.get

    async def stale_get(_id):
        return stale

    monkeypatch.setattr(MCPServer, 'get', stale_get)
    await oauth.mark_needs_reauth(row)
    monkeypatch.setattr(MCPServer, 'get', real_get)

    assert (await MCPServer.get(row.id)).status == 'connected'
    assert await AgentNotification.find({'user_id': 'user-race'}) == []


def test_sign_in_message_explains_disabled_app():
    from cognitrix.mcp.registry import SIGN_IN_NEEDED, sign_in_message

    text = sign_in_message('Gmail', 'disabled')
    assert text.startswith(SIGN_IN_NEEDED)
    assert 'turned off' in text and 'Connected apps' in text
    assert 'expired' not in text and 'revoked' not in text
    assert 'expired or was revoked' in sign_in_message('Gmail')


async def test_disabling_server_clears_its_unread_reconnect_alerts(db):
    from cognitrix.api.routes import mcp as mcp_routes
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.tasks.automation import AgentNotification, create_notification

    row = await _oauth_row('user-clear')
    other = await _oauth_row('user-clear', name='other_gmail')
    await create_notification('user-clear', 'Reconnect Gmail', 'expired', link=f'/settings/apps?server={row.id}')
    await create_notification('user-clear', 'Reconnect Gmail', 'expired', link=f'/settings/apps?server={other.id}')
    await create_notification('user-clear', 'Something else', 'x', link=f'/settings/apps?server={row.id}')

    await mcp_routes._clear_reconnect_alerts(await MCPServer.get(row.id))

    by_link = {(a.title, a.link): bool(a.read_at) for a in await AgentNotification.find({'user_id': 'user-clear'})}
    assert by_link == {
        ('Reconnect Gmail', f'/settings/apps?server={row.id}'): True,
        ('Reconnect Gmail', f'/settings/apps?server={other.id}'): False,
        ('Something else', f'/settings/apps?server={row.id}'): False,
    }


async def test_calendar_poll_skips_disabled_calendars(db, monkeypatch):
    from cognitrix.meetings import calendar_calls
    from cognitrix.models.mcp_server import MCPServer

    await MCPServer(name='gcal_off', owner_id='user-cal', catalog_id='google-calendar',
                    auth_type='oauth', status='connected', enabled=False).save()
    checked = []

    async def fake_check(owner, now=None):
        checked.append(owner)
        return []

    async def no_act(now=None):
        return 0

    monkeypatch.setattr(calendar_calls, 'check', fake_check)
    monkeypatch.setattr(calendar_calls, 'act', no_act)
    await calendar_calls.poll()

    assert checked == []
    assert await calendar_calls.CalendarCallSettings.find({'user_id': 'user-cal'}) == []


async def test_pollers_report_disabled_not_expired(db, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from cognitrix.mcp import oauth
    from cognitrix.meetings import calendar_calls
    from cognitrix.tasks import mail_triggers

    async def disabled(row):
        raise oauth.ReconnectNeeded('Gmail', 'disabled')

    async def a_row(*_a, **_kw):
        return SimpleNamespace(id='x', catalog_id='gmail', name='gmail', account='')

    monkeypatch.setattr(oauth, 'access_token', disabled)
    monkeypatch.setattr(calendar_calls, 'calendar_connection', a_row)
    monkeypatch.setattr(mail_triggers, 'mail_connection', a_row)

    with pytest.raises(calendar_calls.CalendarError, match='turned off'):
        await calendar_calls.check('user-poll')
    trigger = SimpleNamespace(owner_id='user-poll', source_id='x')
    with pytest.raises(mail_triggers.MailCheckError, match='turned off'):
        await mail_triggers._check(trigger, datetime.now(UTC))
