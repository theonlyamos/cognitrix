"""Allow / Ask / Off for a whole connection."""
from types import SimpleNamespace

import pytest

from cognitrix.mcp.registry import connection_access
from cognitrix.safety.permissions import with_connection_level


def test_off_stops_every_agent_and_the_rest_are_defaults():
    assert with_connection_level('allow', 'off') == 'deny'
    assert with_connection_level('auto', 'off') == 'deny'
    assert with_connection_level('auto', 'ask') == 'ask'
    assert with_connection_level('auto', 'allow') == 'allow'
    # The agent's own setting for a tool wins over the connection's default.
    assert with_connection_level('ask', 'allow') == 'ask'
    assert with_connection_level('deny', 'allow') == 'deny'
    assert with_connection_level('allow', 'auto') == 'allow'
    assert with_connection_level('auto', None) == 'auto'


def test_unknown_saved_values_follow_each_agent():
    assert connection_access(None) == 'auto'
    assert connection_access('OFF') == 'off'
    assert connection_access('sometimes') == 'auto'


@pytest.mark.asyncio
async def test_off_is_checked_again_as_the_call_starts(monkeypatch):
    from cognitrix.mcp import client as mcp_client
    from cognitrix.mcp import registry
    from cognitrix.models.mcp_server import MCPServer

    row = SimpleNamespace(id='s1', name='Notion', enabled=True, access='off')

    async def get(key):
        return row

    async def dynamic():
        return SimpleNamespace(revision=lambda key: 1, is_connected=lambda key: True)

    async def prepare(client, config, revision=None):
        return None

    monkeypatch.setattr(MCPServer, 'get', staticmethod(get))
    monkeypatch.setattr(mcp_client, 'get_dynamic_client', dynamic)
    monkeypatch.setattr(registry, 'prepare', prepare)
    monkeypatch.setattr(registry, 'config_from_row', lambda r: r)
    assert 'switched off for agents' in await registry.prepare_key('s1')
    row.access = 'ask'
    assert await registry.prepare_key('s1') is None
