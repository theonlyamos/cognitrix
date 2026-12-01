"""Allow / Ask / Off for a whole connection."""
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
