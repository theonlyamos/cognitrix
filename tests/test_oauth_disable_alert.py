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

    await oauth.mark_needs_reauth(row)

    assert updated == [({'id': special_id}, {'status': 'needs_reauth'})]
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
