"""Phase 1 tests for DynamicMCPClient mcp v2.3.0 migration & ephemeral notifications."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.client.subscriptions import ListenNotSupportedError, ResourceUpdated, SubscriptionLost, ToolsListChanged
from mcp.shared.exceptions import MCPError

from cognitrix.mcp import app_views
from cognitrix.mcp import client as mcp_client_mod
from cognitrix.mcp import tools as mcp_tools
from cognitrix.mcp.client import DynamicMCPClient, _ListenBackoff
from cognitrix.mcp.server_manager import MCPServerConfig, MCPTransportType

DEMO = str(Path(__file__).parent / 'fixtures' / 'mcp_apps_demo.py')

# Minimal real legacy (2025-11-25) stdio JSON-RPC MCP server that rejects
# server/discover with -32601, negotiates 2025-11-25 via initialize, supports
# resources/subscribe + unsubscribe, and emits notifications on tool calls.
LEGACY_STDIO_SERVER = textwrap.dedent('''\
    import json
    import sys

    subscribed = set()

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "server/discover":
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}})
        elif method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {
                        "tools": {"listChanged": True},
                        "resources": {"subscribe": True, "listChanged": True},
                        "extensions": {"io.modelcontextprotocol/events": {"listChanged": True}},
                    },
                    "serverInfo": {"name": "legacy-demo", "version": "1.0"},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "trigger_tools_changed",
                            "description": "Emit tools/list_changed",
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                        {
                            "name": "trigger_resource_updated",
                            "description": "Emit resources/updated",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"uri": {"type": "string"}},
                                "required": ["uri"],
                            },
                        },
                    ]
                },
            })
        elif method == "resources/subscribe":
            uri = params.get("uri")
            if uri:
                subscribed.add(uri)
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "resources/unsubscribe":
            uri = params.get("uri")
            subscribed.discard(uri)
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "trigger_tools_changed":
                send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed", "params": {}})
                send({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": "tools-notified"}]}})
            elif name == "trigger_resource_updated":
                uri = args.get("uri", "ui://legacy/screen.html")
                if uri in subscribed:
                    send({"jsonrpc": "2.0", "method": "notifications/resources/updated", "params": {"uri": uri}})
                send({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": f"sub={uri in subscribed}"}]}})
            else:
                send({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": "ok"}]}})
        elif req_id is not None:
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
''')


def test_importing_client_keeps_mcp_lazy():
    """Importing cognitrix.mcp.client must not eagerly load the heavy mcp SDK."""
    code = (
        "import sys; "
        "import cognitrix.mcp.client; "
        "loaded = [m for m in sys.modules if m == 'mcp' or m.startswith('mcp.')]; "
        "assert not loaded, f'Eagerly imported: {loaded}'"
    )
    proc = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.asyncio
async def test_modern_2026_stdio_connect_capabilities_ui_and_cleanup():
    """Real 2026-07-28 stdio server negotiates modern protocol, UI extension, capabilities, and listen stream."""
    client = DynamicMCPClient()
    config = MCPServerConfig(
        id='srv-modern-1',
        name='Tasks Demo',
        transport=MCPTransportType.STDIO,
        command=sys.executable,
        args=[DEMO],
    )
    try:
        assert await client.connect_to_server(config) is True
        key = config.key
        assert client.is_connected(key)
        assert client.get_protocol_version(key) == '2026-07-28'
        caps = client.get_capabilities(key)
        assert caps.get('tools', {}).get('listChanged') is True
        assert caps.get('resources', {}).get('subscribe') is True
        assert 'io.modelcontextprotocol/ui' in (caps.get('extensions') or {})
        assert client.supports_events_extension(key) is False
        # Streams tuple must remain preserved for existing disconnect/recovery tests.
        assert isinstance(client.connections[key].get('streams'), tuple)
        assert len(client.connections[key]['streams']) == 2

        tools = await client.list_tools(key)
        assert tools is not None
        by_name = {t['name']: t for t in tools}
        assert by_name['show_board']['ui']['resource_uri'] == 'ui://tasks/board.html'

        # Subscribing to a resource on 2026-07-28 restarts subscriptions/listen and waits for ack.
        assert await client.subscribe_resource(key, 'ui://tasks/board.html') is True
        # Duplicate subscribe while listening is a fast no-op returning True.
        assert await client.subscribe_resource(key, 'ui://tasks/board.html') is True
        assert 'ui://tasks/board.html' in client._resource_subscriptions[key]
        assert key in client._listen_tasks and not client._listen_tasks[key].done()

        assert await client.unsubscribe_resource(key, 'ui://tasks/board.html') is True
        assert 'ui://tasks/board.html' not in client._resource_subscriptions.get(key, set())
    finally:
        await client.disconnect_all()

    assert not client.is_connected(config.key)
    assert client.get_protocol_version(config.key) is None
    assert client.get_capabilities(config.key) == {}
    assert config.key not in client._listen_tasks
    assert config.key not in client._resource_subscriptions


@pytest.mark.asyncio
async def test_legacy_2025_fallback_and_wire_notifications(tmp_path):
    """Real legacy 2025-11-25 stdio server falls back from discover -> initialize and delivers notifications."""
    script = tmp_path / 'legacy_server.py'
    script.write_text(LEGACY_STDIO_SERVER, encoding='utf-8')

    mcp_tools.clear_dynamic_mcp_tools()
    app_views._html_cache.clear()
    app_views._screen_versions.clear()

    client = DynamicMCPClient()
    config = MCPServerConfig(
        id='srv-legacy-uuid',
        name='Legacy App',
        transport=MCPTransportType.STDIO,
        command=sys.executable,
        args=[str(script)],
    )

    tools_events: list[str] = []
    resource_events: list[tuple[str, str]] = []
    tools_done = asyncio.Event()
    res_done = asyncio.Event()

    async def on_tools(srv: str) -> None:
        tools_events.append(srv)
        tools_done.set()

    def on_resource(srv: str, uri: str) -> None:
        resource_events.append((srv, uri))
        res_done.set()

    unsub_tools = client.on_tools_changed(on_tools)
    unsub_res = client.on_resource_updated(on_resource)
    try:
        assert await client.connect_to_server(config) is True
        key = config.key
        assert client.get_protocol_version(key) == '2025-11-25'
        assert client.supports_events_extension(key) is True
        assert key not in client._listen_tasks  # legacy uses message_handler, not subscriptions/listen

        tools = await client.list_tools(key)
        assert tools is not None and len(tools) == 2
        wrapper = mcp_tools.create_mcp_tool_wrapper(config.name, tools[0], connection_key=key)
        mcp_tools._dynamic_mcp_tools[wrapper.name] = wrapper
        assert wrapper.name in mcp_tools.get_dynamic_mcp_tools()

        # Trigger notifications/tools/list_changed over legacy wire
        assert client.get_tools_version(key) == 0
        await client.call_tool(key, 'trigger_tools_changed', {})
        await asyncio.wait_for(tools_done.wait(), timeout=5.0)
        assert tools_events == [key]
        assert client.get_tools_version(key) == 1
        assert key not in client.tool_annotations
        assert key not in client.tool_ui
        assert wrapper.name not in mcp_tools.get_dynamic_mcp_tools()

        # Subscribe to resource on legacy server and trigger notifications/resources/updated
        uri = 'ui://legacy/screen.html'
        app_views._html_cache[(key, uri)] = (999999999.0, '<h1>old</h1>', {})
        v_before = app_views.screen_version(key, uri)

        assert await client.subscribe_resource(key, uri) is True
        await client.call_tool(key, 'trigger_resource_updated', {'uri': uri})
        await asyncio.wait_for(res_done.wait(), timeout=5.0)

        assert resource_events == [(key, uri)]
        assert (key, uri) not in app_views._html_cache
        assert app_views.screen_version(key, uri) == v_before + 1

        assert await client.unsubscribe_resource(key, uri) is True
    finally:
        unsub_tools()
        unsub_res()
        await client.disconnect_all()
        mcp_tools.clear_dynamic_mcp_tools()
        app_views._html_cache.clear()
        app_views._screen_versions.clear()

    # tools_version stays monotonic across disconnect
    assert client.get_tools_version(config.key) == 1


@pytest.mark.asyncio
async def test_modern_listen_events_invalidate_tools_and_app_views():
    """2026-07-28 subscriptions/listen ToolsListChanged and ResourceUpdated dispatch end-to-end."""
    mcp_tools.clear_dynamic_mcp_tools()
    app_views._html_cache.clear()
    app_views._screen_versions.clear()

    key = 'uuid-srv-2026'
    uri = 'ui://app/dashboard.html'
    queue: asyncio.Queue[Any] = asyncio.Queue()

    class _FakeSub:
        def __aiter__(self):
            return self

        async def __anext__(self):
            item = await queue.get()
            if item is None:
                raise StopAsyncIteration
            return item

    class _FakeClient:
        def __init__(self):
            self.listen_calls: list[tuple[bool, list[str]]] = []

        @asynccontextmanager
        async def listen(self, *, tools_list_changed=False, resource_subscriptions=()):
            self.listen_calls.append((tools_list_changed, list(resource_subscriptions)))
            yield _FakeSub()

    client = DynamicMCPClient()
    fake = _FakeClient()
    config = MCPServerConfig(id=key, name='My Server!', transport=MCPTransportType.HTTP, url='https://example.com/mcp')
    client.clients[key] = fake
    client.sessions[key] = object()
    client.connections[key] = {'type': 'http', 'config': config}
    client.protocol_versions[key] = '2026-07-28'
    client.capabilities[key] = {'tools': {'listChanged': True}, 'resources': {'subscribe': True}}
    client.tool_annotations[key] = {'ping': {'readOnlyHint': True}}
    client.tool_ui[key] = {'ping': {'resource_uri': uri, 'visibility': ['model', 'app']}}

    wrapped = mcp_tools.create_mcp_tool_wrapper(config.name, {'name': 'ping'}, connection_key=key)
    mcp_tools._dynamic_mcp_tools[wrapped.name] = wrapped
    app_views._html_cache[(key, uri)] = (999999999.0, '<p>v1</p>', {})

    tools_hit = asyncio.Event()
    res_hit = asyncio.Event()

    def failing_cb(*_args):
        raise RuntimeError('boom')

    client.on_tools_changed(failing_cb)
    client.on_tools_changed(lambda s: tools_hit.set() if s == key else None)
    client.on_resource_updated(failing_cb)
    client.on_resource_updated(lambda s, u: res_hit.set() if (s, u) == (key, uri) else None)

    try:
        assert await client.subscribe_resource(key, uri) is True
        assert fake.listen_calls[-1] == (True, [uri])

        await queue.put(ToolsListChanged())
        await asyncio.wait_for(tools_hit.wait(), timeout=2.0)
        assert key not in client.tool_annotations
        assert key not in client.tool_ui
        assert client.get_tools_version(key) == 1
        assert wrapped.name not in mcp_tools.get_dynamic_mcp_tools()

        await queue.put(ResourceUpdated(uri=uri))
        await asyncio.wait_for(res_hit.wait(), timeout=2.0)
        assert (key, uri) not in app_views._html_cache
        assert app_views.screen_version(key, uri) == 1
    finally:
        await client.disconnect_from_server(key)
        mcp_tools.clear_dynamic_mcp_tools()
        app_views._html_cache.clear()
        app_views._screen_versions.clear()


@pytest.mark.asyncio
async def test_listen_stops_on_not_supported_and_method_not_found():
    """ListenNotSupportedError and MCPError(-32601) terminate listening without retrying."""
    for exc in (ListenNotSupportedError('2025-11-25'), MCPError(-32601, 'Method not found')):
        calls = 0

        class _RejectClient:
            def __init__(self, error):
                self._error = error

            @asynccontextmanager
            async def listen(self, **_kwargs):
                nonlocal calls
                calls += 1
                raise self._error
                yield  # pragma: no cover

        client = DynamicMCPClient()
        key = 'srv-reject'
        client.clients[key] = _RejectClient(exc)
        client.sessions[key] = object()
        client.protocol_versions[key] = '2026-07-28'
        client.capabilities[key] = {'tools': {'listChanged': True}}

        ok = await client._start_listen(key, client.clients[key], wait_acked=True)
        assert ok is False
        # Wait briefly for task completion
        task = client._listen_tasks.get(key)
        if task is not None:
            await asyncio.wait_for(task, timeout=2.0)
        assert calls == 1
        assert key not in client._listen_tasks


def test_serverless_backoff_policy():
    """Quick drops and hourly reopen cap escalate to serverless backoff tiers."""
    b = _ListenBackoff()
    t = 1000.0
    # First 2 quick drops use normal exponential backoff (1s, 2s)
    assert b.record_drop(1.0, t) == mcp_client_mod.LISTEN_BACKOFF_INITIAL
    assert b.record_drop(1.0, t + 2) == mcp_client_mod.LISTEN_BACKOFF_INITIAL * 2
    # 3rd consecutive quick drop hits serverless backoff tier 0 -> 1 -> 2
    assert b.record_drop(1.0, t + 5) == mcp_client_mod.LISTEN_SERVERLESS_BACKOFF[0]
    assert b.record_drop(1.0, t + 70) == mcp_client_mod.LISTEN_SERVERLESS_BACKOFF[1]
    assert b.record_drop(1.0, t + 200) == mcp_client_mod.LISTEN_SERVERLESS_BACKOFF[2]
    # A long-lived stream resets consecutive quick drops, but 5+ reopens in 1 hour still triggers serverless backoff
    assert b.record_drop(120.0, t + 500) == mcp_client_mod.LISTEN_SERVERLESS_BACKOFF[0]


@pytest.mark.asyncio
async def test_listen_reconnect_invalidates_tools_after_subscription_lost(monkeypatch):
    """After SubscriptionLost, re-entering listen() invalidates tools (no replay)."""
    monkeypatch.setattr(mcp_client_mod, 'LISTEN_BACKOFF_INITIAL', 0.01)
    monkeypatch.setattr(mcp_client_mod, 'LISTEN_SERVERLESS_BACKOFF', (0.01, 0.02, 0.03))

    reconnected = asyncio.Event()
    attempt = 0

    class _FlakyClient:
        @asynccontextmanager
        async def listen(self, **_kwargs):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                class _DropSub:
                    def __aiter__(self):
                        return self

                    async def __anext__(self):
                        raise SubscriptionLost('dropped')

                yield _DropSub()
            else:
                reconnected.set()

                class _WaitSub:
                    def __aiter__(self):
                        return self

                    async def __anext__(self):
                        await asyncio.sleep(60)

                yield _WaitSub()

    client = DynamicMCPClient()
    key = 'srv-flaky'
    client.clients[key] = _FlakyClient()
    client.sessions[key] = object()
    client.protocol_versions[key] = '2026-07-28'
    client.capabilities[key] = {'tools': {'listChanged': True}}
    client.tool_annotations[key] = {'t': {'readOnlyHint': True}}

    tools_invalidated = asyncio.Event()
    client.on_tools_changed(lambda s: tools_invalidated.set() if s == key else None)

    try:
        assert await client._start_listen(key, client.clients[key], wait_acked=True) is True
        await asyncio.wait_for(reconnected.wait(), timeout=2.0)
        await asyncio.wait_for(tools_invalidated.wait(), timeout=2.0)
        assert client.get_tools_version(key) == 1
        assert key not in client.tool_annotations
    finally:
        await client.disconnect_from_server(key)


@pytest.mark.asyncio
async def test_legacy_subscribe_returns_false_when_unsupported():
    """Legacy servers without resources.subscribe return False cleanly without calling session."""
    client = DynamicMCPClient()
    key = 'srv-nosub'
    called = False

    class _FakeSession:
        async def subscribe_resource(self, uri):
            nonlocal called
            called = True

    client.sessions[key] = _FakeSession()
    client.protocol_versions[key] = '2025-11-25'
    client.capabilities[key] = {'resources': {'listChanged': True}}

    assert await client.subscribe_resource(key, 'ui://x/y.html') is False
    assert called is False


def test_remove_server_tools_matches_connection_key_and_sanitized_prefixes():
    """remove_server_tools removes tools by _mcp_server UUID key as well as raw/sanitized name prefixes."""
    mcp_tools.clear_dynamic_mcp_tools()
    try:
        t_uuid = mcp_tools.create_mcp_tool_wrapper('My CRM!', {'name': 'list_deals'}, connection_key='uuid-123')
        t_prefix = mcp_tools.create_mcp_tool_wrapper('plain', {'name': 'ping'}, connection_key='plain')
        t_other = mcp_tools.create_mcp_tool_wrapper('Other', {'name': 'keep'}, connection_key='uuid-999')
        for t in (t_uuid, t_prefix, t_other):
            mcp_tools._dynamic_mcp_tools[t.name] = t

        removed = mcp_tools.remove_server_tools('uuid-123')
        assert removed == 1
        assert t_uuid.name not in mcp_tools.get_dynamic_mcp_tools()
        assert t_prefix.name in mcp_tools.get_dynamic_mcp_tools()
        assert t_other.name in mcp_tools.get_dynamic_mcp_tools()

        # Also works when matched by display_name with punctuation
        t_no_attr = SimpleNamespace(name='My_CRM__extra')
        mcp_tools._dynamic_mcp_tools['My_CRM__extra'] = t_no_attr  # type: ignore[assignment]
        assert mcp_tools.remove_server_tools('missing-key', display_name='My CRM!') == 1
        assert 'My_CRM__extra' not in mcp_tools.get_dynamic_mcp_tools()
        assert t_other.name in mcp_tools.get_dynamic_mcp_tools()
    finally:
        mcp_tools.clear_dynamic_mcp_tools()


@pytest.mark.asyncio
async def test_test_connection_uses_config_key_when_id_differs_from_name():
    """test_connection works when server_config.id differs from server_config.name."""
    client = DynamicMCPClient()
    config = MCPServerConfig(
        id='uuid-test-conn',
        name='Tasks Display Name',
        transport=MCPTransportType.STDIO,
        command=sys.executable,
        args=[DEMO],
    )
    res = await client.test_connection(config)
    assert res['success'] is True
    assert res['tool_count'] >= 3


@pytest.mark.asyncio
async def test_listen_unsupported_short_circuits_subsequent_subscribe_and_clears_on_disconnect():
    """Once a server rejects subscriptions/listen, later subscribe_resource calls do not re-probe until disconnect."""
    for exc in (
        ListenNotSupportedError('2025-11-25'),
        MCPError(-32601, 'Method not found'),
        MCPError(-32602, 'Invalid params'),
    ):
        calls = 0

        class _RejectClient:
            def __init__(self, error):
                self._error = error

            @asynccontextmanager
            async def listen(self, **_kwargs):
                nonlocal calls
                calls += 1
                raise self._error
                yield  # pragma: no cover

        client = DynamicMCPClient()
        key = 'srv-unsupported'
        client.clients[key] = _RejectClient(exc)
        client.sessions[key] = object()
        client.protocol_versions[key] = '2026-07-28'
        client.capabilities[key] = {'tools': {'listChanged': True}}

        assert await client._start_listen(key, client.clients[key], wait_acked=True) is False
        task = client._listen_tasks.get(key)
        if task is not None:
            await asyncio.wait_for(task, timeout=2.0)
        assert calls == 1
        assert key in client._listen_unsupported

        # Subsequent subscribe_resource and _start_listen must return False without calling listen() again.
        assert await client.subscribe_resource(key, 'ui://app/page1.html') is False
        assert await client.subscribe_resource(key, 'ui://app/page2.html') is False
        assert await client._start_listen(key, client.clients[key], wait_acked=True) is False
        assert calls == 1
        assert key not in client._resource_subscriptions

        # Disconnecting clears the unsupported flag.
        await client.disconnect_from_server(key)
        assert key not in client._listen_unsupported


@pytest.mark.asyncio
async def test_legacy_subscribe_and_unsubscribe_suppress_mcp_deprecation_warning():
    """Legacy subscribe_resource/unsubscribe_resource suppress MCPDeprecationWarning specifically."""
    import warnings

    from mcp.shared.exceptions import MCPDeprecationWarning

    client = DynamicMCPClient()
    key = 'srv-legacy-warn'
    seen: list[tuple[str, str]] = []

    class _WarnSession:
        async def subscribe_resource(self, uri):
            warnings.warn('resources/subscribe deprecated', MCPDeprecationWarning, stacklevel=1)
            seen.append(('sub', uri))

        async def unsubscribe_resource(self, uri):
            warnings.warn('resources/unsubscribe deprecated', MCPDeprecationWarning, stacklevel=1)
            seen.append(('unsub', uri))

    client.sessions[key] = _WarnSession()
    client.protocol_versions[key] = '2025-11-25'
    client.capabilities[key] = {'resources': {'subscribe': True}}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        assert await client.subscribe_resource(key, 'ui://app/main.html') is True
        assert await client.unsubscribe_resource(key, 'ui://app/main.html') is True

    assert seen == [('sub', 'ui://app/main.html'), ('unsub', 'ui://app/main.html')]
    assert [w for w in caught if issubclass(w.category, MCPDeprecationWarning)] == []


def test_remove_server_tools_does_not_evict_other_server_with_overlapping_prefix():
    """When _mcp_server is set, overlapping display-name prefixes (e.g. 'git' vs 'git_hub') must not cross-evict."""
    mcp_tools.clear_dynamic_mcp_tools()
    try:
        t_git = mcp_tools.create_mcp_tool_wrapper('git', {'name': 'status'}, connection_key='uuid-git')
        t_github = mcp_tools.create_mcp_tool_wrapper('git_hub', {'name': 'create_issue'}, connection_key='uuid-github')
        for t in (t_git, t_github):
            mcp_tools._dynamic_mcp_tools[t.name] = t

        removed = mcp_tools.remove_server_tools('uuid-git', display_name='git')
        assert removed == 1
        remaining = mcp_tools.get_dynamic_mcp_tools()
        assert t_git.name not in remaining
        assert t_github.name in remaining
    finally:
        mcp_tools.clear_dynamic_mcp_tools()
