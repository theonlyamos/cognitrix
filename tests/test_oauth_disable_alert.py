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
