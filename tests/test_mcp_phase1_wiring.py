"""Phase 1 MCP wiring tests: OAuth 2026-07-28 probe + legacy fallback, FastAPI
lifespan teardown of DynamicMCPClient, and MCP Apps screen invalidation/signaling."""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import ipaddress
import json
import logging
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

_REAL_CLIENT = httpx.AsyncClient


# ------------------------------------------------------------------ OAuth probe


@pytest.fixture
def public_dns(monkeypatch):
    from cognitrix.mcp import netcheck

    async def resolve(host, port):
        return [ipaddress.ip_address('93.184.216.34')]

    monkeypatch.setattr(netcheck, '_resolve_host', resolve)


def _mock_http(monkeypatch, handler):
    calls: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request, len(calls))

    def make_client(*args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(wrapped)
        return _REAL_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, 'AsyncClient', make_client)
    return calls


def test_oauth_protocol_constants_and_bodies():
    from cognitrix.mcp import oauth

    assert oauth.MCP_PROTOCOL_VERSION == '2026-07-28'
    assert oauth.LEGACY_MCP_PROTOCOL_VERSION == '2025-11-25'
    assert oauth._discover_body() == {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'server/discover',
        'params': {},
    }
    init_body = oauth._initialize_body()
    assert init_body['method'] == 'initialize'
    assert init_body['params']['protocolVersion'] == '2025-11-25'


async def test_probe_uses_2026_07_28_discover_and_fast_returns_on_200(public_dns, monkeypatch):
    from cognitrix.mcp import oauth

    calls = _mock_http(
        monkeypatch,
        lambda req, n: httpx.Response(
            200,
            json={'jsonrpc': '2.0', 'id': 1, 'result': {'protocolVersion': '2026-07-28'}},
        ),
    )

    resp = await oauth.probe('https://mcp.example.com/mcp', token='tok-1', headers={'X-Team': 'acme'})
    assert resp is not None and resp.status_code == 200
    assert len(calls) == 1
    assert json.loads(calls[0].content) == oauth._discover_body()
    assert calls[0].headers['mcp-protocol-version'] == '2026-07-28'
    assert calls[0].headers['authorization'] == 'Bearer tok-1'
    assert calls[0].headers['x-team'] == 'acme'


@pytest.mark.parametrize('status', [401, 403, 404, 405])
async def test_probe_fast_returns_without_retry_on_auth_or_sse_statuses(public_dns, monkeypatch, status):
    from cognitrix.mcp import oauth

    extra = {'WWW-Authenticate': 'Bearer resource_metadata="https://mcp.example.com/.well-known/prm"'} if status == 401 else {}
    calls = _mock_http(monkeypatch, lambda req, n: httpx.Response(status, headers=extra))

    resp = await oauth.probe('https://mcp.example.com/mcp')
    assert resp is not None and resp.status_code == status
    assert len(calls) == 1
    assert json.loads(calls[0].content)['method'] == 'server/discover'
    assert calls[0].headers['mcp-protocol-version'] == '2026-07-28'
    if status == 401:
        assert 'resource_metadata' in resp.headers['WWW-Authenticate']


@pytest.mark.parametrize('reject_status', [400, 422])
async def test_probe_falls_back_to_legacy_initialize_on_http_400_422(public_dns, monkeypatch, reject_status):
    from cognitrix.mcp import oauth

    def handler(req: httpx.Request, call_num: int) -> httpx.Response:
        if call_num == 1:
            return httpx.Response(reject_status, json={'error': 'unknown method'})
        return httpx.Response(
            200,
            json={'jsonrpc': '2.0', 'id': 1, 'result': {'protocolVersion': '2025-11-25'}},
        )

    calls = _mock_http(monkeypatch, handler)

    resp = await oauth.probe('https://legacy.example.com/mcp', token='tok-2', headers={'X-Key': 'k'})
    assert resp is not None and resp.status_code == 200
    assert len(calls) == 2

    assert json.loads(calls[0].content) == oauth._discover_body()
    assert calls[0].headers['mcp-protocol-version'] == '2026-07-28'

    assert json.loads(calls[1].content) == oauth._initialize_body()
    assert calls[1].headers['mcp-protocol-version'] == '2025-11-25'
    assert calls[1].headers['authorization'] == 'Bearer tok-2'
    assert calls[1].headers['x-key'] == 'k'


@pytest.mark.parametrize('rpc_code', [-32600, -32601, -32602])
async def test_probe_falls_back_to_legacy_initialize_on_jsonrpc_method_error(public_dns, monkeypatch, rpc_code):
    from cognitrix.mcp import oauth

    def handler(req: httpx.Request, call_num: int) -> httpx.Response:
        if call_num == 1:
            return httpx.Response(
                200,
                json={'jsonrpc': '2.0', 'id': 1, 'error': {'code': rpc_code, 'message': 'Method not found'}},
            )
        return httpx.Response(
            200,
            json={'jsonrpc': '2.0', 'id': 1, 'result': {'protocolVersion': '2025-11-25'}},
        )

    calls = _mock_http(monkeypatch, handler)

    resp = await oauth.probe('https://legacy-rpc.example.com/mcp')
    assert resp is not None and resp.status_code == 200
    assert resp.json()['result']['protocolVersion'] == '2025-11-25'
    assert len(calls) == 2
    assert json.loads(calls[0].content)['method'] == 'server/discover'
    assert calls[0].headers['mcp-protocol-version'] == '2026-07-28'
    assert json.loads(calls[1].content)['method'] == 'initialize'
    assert calls[1].headers['mcp-protocol-version'] == '2025-11-25'


async def test_probe_does_not_retry_on_other_jsonrpc_error_codes(public_dns, monkeypatch):
    from cognitrix.mcp import oauth

    calls = _mock_http(
        monkeypatch,
        lambda req, n: httpx.Response(
            200,
            json={'jsonrpc': '2.0', 'id': 1, 'error': {'code': -32000, 'message': 'Internal error'}},
        ),
    )

    resp = await oauth.probe('https://mcp.example.com/mcp')
    assert resp is not None and resp.status_code == 200
    assert len(calls) == 1


async def test_probe_falls_back_on_sse_wrapped_jsonrpc_method_not_found(public_dns, monkeypatch):
    from cognitrix.mcp import oauth

    def handler(req: httpx.Request, call_num: int) -> httpx.Response:
        if call_num == 1:
            body = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"not found"}}\n\n'
            return httpx.Response(200, text=body, headers={'Content-Type': 'text/event-stream'})
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'protocolVersion': '2025-11-25'}})

    calls = _mock_http(monkeypatch, handler)
    resp = await oauth.probe('https://sse-jsonrpc.example.com/mcp')
    assert resp is not None and resp.status_code == 200
    assert len(calls) == 2
    assert json.loads(calls[1].content)['method'] == 'initialize'


# ------------------------------------------------------------------ FastAPI lifespan teardown


@pytest.fixture
def quiet_lifespan(monkeypatch):
    """FastAPI lifespan with unrelated background services stubbed out."""
    from cognitrix.api import main

    events: list[str] = []
    never = asyncio.Event()

    async def nothing(*args, **kwargs):
        return None

    async def forever(*args, **kwargs):
        await never.wait()

    def loop(name):
        def make(*args, **kwargs):
            events.append(name)
            return forever()
        return make

    class Devices:
        def hold_scheduling(self):
            events.append('hold')

        async def start(self):
            return None

        async def stop(self):
            events.append('devices_stopped')

    devices = Devices()

    @contextlib.asynccontextmanager
    async def relay(app):
        yield

    class Skills:
        async def discover_all(self):
            return None

    for name, value in {
        'initialize_database': nothing,
        'run_recovery_pass': nothing,
        'scheduler_loop': loop('scheduler'),
        'recovery_loop': loop('recovery'),
        'start_attachment_maintenance': lambda: None,
        'stop_attachment_maintenance': nothing,
        'relay_listener': relay,
    }.items():
        monkeypatch.setattr(main, name, value)

    patches = {
        'cognitrix.devices.service': {'service': lambda: devices},
        'cognitrix.hosted_apps.store': {
            'sleeper_loop': loop('apps'),
            'move_into_apps_folder': nothing,
            'backfill_icons': nothing,
        },
        'cognitrix.knowledge': {'refresher_loop': loop('knowledge')},
        'cognitrix.meetings.notes': {'fail_interrupted': nothing},
        'cognitrix.meetings.live': {'resume_interrupted': nothing},
        'cognitrix.skills.manager': {'get_skill_manager': Skills},
        'cognitrix.swarms.service': {'recover': nothing},
        'cognitrix.arena.service': {'recover': nothing},
        'cognitrix.sessions.resume': {'recovery_loop': loop('chats'), 'shutting_down': lambda: None},
        'cognitrix.usage.harness_limits': {'waiting_loop': loop('held')},
        'cognitrix.agents.templates': {'upgrade_default_assistants': nothing, 'grant_default_tools': nothing},
        'cognitrix.agents.all_tools': {'upgrade_main_assistants': nothing},
        'cognitrix.computer.paired.store': {'forget_old_pcs': nothing},
        'cognitrix.computer.paired.connector': {'forget_old_link': lambda: None},
        'cognitrix.channels.service': {'start_channels': nothing, 'stop_channels': nothing},
        'cognitrix.agent_email.service': {'start_email': nothing, 'stop_email': nothing},
        'cognitrix.tailscale.service': {'start': nothing, 'stop': nothing},
        'cognitrix.celery_worker': {'stop_worker_when_idle_loop': loop('worker_rest')},
        'cognitrix.common.warmup': {
            'start': lambda *a, **k: events.append('warmup_start'),
            'stop': lambda *a, **k: events.append('warmup_stop'),
        },
        'cognitrix.common.quiet': {
            'start': lambda *a, **k: events.append('quiet_start'),
            'stop': lambda *a, **k: events.append('quiet_stop'),
        },
    }
    for module_name, values in patches.items():
        module = importlib.import_module(module_name)
        for attr, value in values.items():
            monkeypatch.setattr(module, attr, value)
    from cognitrix.computer.paired.hub import hub
    monkeypatch.setattr(hub, 'serving', hub.serving)
    return main, events


async def test_lifespan_disconnects_active_mcp_client(quiet_lifespan, monkeypatch):
    main, events = quiet_lifespan
    disconnected = []

    class FakeMCPClient:
        async def disconnect_all(self):
            disconnected.append('called')

    fake_mod = SimpleNamespace(_dynamic_client=FakeMCPClient())
    monkeypatch.setitem(sys.modules, 'cognitrix.mcp.client', fake_mod)

    async with main.lifespan(main.app):
        assert disconnected == []

    assert disconnected == ['called']
    assert 'warmup_stop' in events and 'quiet_stop' in events


async def test_lifespan_skips_lazy_import_when_mcp_unused(quiet_lifespan, monkeypatch):
    main, events = quiet_lifespan
    monkeypatch.delitem(sys.modules, 'cognitrix.mcp.client', raising=False)

    async with main.lifespan(main.app):
        assert 'cognitrix.mcp.client' not in sys.modules

    assert 'cognitrix.mcp.client' not in sys.modules
    assert 'warmup_stop' in events


async def test_lifespan_skips_when_dynamic_client_is_none(quiet_lifespan, monkeypatch):
    main, events = quiet_lifespan
    monkeypatch.setitem(sys.modules, 'cognitrix.mcp.client', SimpleNamespace(_dynamic_client=None))

    async with main.lifespan(main.app):
        pass

    assert 'warmup_stop' in events


async def test_lifespan_survives_mcp_disconnect_timeout(quiet_lifespan, monkeypatch, caplog):
    main, events = quiet_lifespan
    assert main._MCP_SHUTDOWN_TIMEOUT == 10.0
    monkeypatch.setattr(main, '_MCP_SHUTDOWN_TIMEOUT', 0.05)

    hang = asyncio.Event()

    class HangingMCPClient:
        async def disconnect_all(self):
            await hang.wait()

    monkeypatch.setitem(sys.modules, 'cognitrix.mcp.client', SimpleNamespace(_dynamic_client=HangingMCPClient()))

    with caplog.at_level(logging.WARNING, logger='cognitrix.log'):
        async with main.lifespan(main.app):
            pass

    assert any('Timed out waiting for MCP connections to close' in rec.message for rec in caplog.records)
    assert 'warmup_stop' in events and 'quiet_stop' in events


async def test_lifespan_records_non_timeout_mcp_disconnect_error(quiet_lifespan, monkeypatch):
    main, events = quiet_lifespan

    class BrokenMCPClient:
        async def disconnect_all(self):
            raise RuntimeError('mcp teardown boom')

    monkeypatch.setitem(sys.modules, 'cognitrix.mcp.client', SimpleNamespace(_dynamic_client=BrokenMCPClient()))

    with pytest.raises(RuntimeError, match='mcp teardown boom'):
        async with main.lifespan(main.app):
            pass

    assert 'warmup_stop' in events and 'quiet_stop' in events


async def test_lifespan_disconnects_mcp_when_asyncio_module_is_stubbed(quiet_lifespan, monkeypatch):
    main, events = quiet_lifespan
    disconnected = []

    class FakeMCPClient:
        async def disconnect_all(self):
            disconnected.append('called')

    monkeypatch.setitem(sys.modules, 'cognitrix.mcp.client', SimpleNamespace(_dynamic_client=FakeMCPClient()))
    monkeypatch.setattr(
        main,
        'asyncio',
        SimpleNamespace(
            CancelledError=asyncio.CancelledError,
            create_task=asyncio.create_task,
            gather=asyncio.gather,
        ),
    )

    async with main.lifespan(main.app):
        pass

    assert disconnected == ['called']
    assert 'warmup_stop' in events and 'quiet_stop' in events


# ------------------------------------------------------------------ App views invalidation & signaling


@pytest.fixture
async def views_env(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema
    from cognitrix.mcp import app_views
    from cognitrix.sessions import runs

    db_file = str(tmp_path / 'phase1_views.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    app_views._html_cache.clear()
    app_views._screen_versions.clear()
    app_views._active_screens.clear()
    app_views._contexts.clear()
    runs._RUNS.clear()
    yield
    app_views._html_cache.clear()
    app_views._screen_versions.clear()
    app_views._active_screens.clear()
    app_views._contexts.clear()
    runs._RUNS.clear()


def _html_resource(html: str, ui: dict | None = None):
    item = SimpleNamespace(mime_type='text/html;profile=mcp-app', text=html, blob=None, meta={'ui': ui or {}})
    return SimpleNamespace(contents=[item])


async def test_invalidate_screen_single_uri_and_server_wide(views_env):
    from cognitrix.mcp import app_views

    now = time.monotonic()
    app_views._html_cache[('srv1', 'ui://app/a.html')] = (now, '<h1>a</h1>', {})
    app_views._html_cache[('srv1', 'ui://app/b.html')] = (now, '<h1>b</h1>', {})
    app_views._html_cache[('srv2', 'ui://other/a.html')] = (now, '<h1>other</h1>', {})

    assert app_views.screen_version('srv1', 'ui://app/a.html') == 0

    evicted = app_views.invalidate_screen('srv1', 'ui://app/a.html')
    assert evicted == 1
    assert ('srv1', 'ui://app/a.html') not in app_views._html_cache
    assert ('srv1', 'ui://app/b.html') in app_views._html_cache
    assert ('srv2', 'ui://other/a.html') in app_views._html_cache
    assert app_views.screen_version('srv1', 'ui://app/a.html') == 1
    assert app_views.screen_version('srv1', 'ui://app/b.html') == 0
    assert app_views.screen_version('srv2', 'ui://other/a.html') == 0

    # Repeat single-URI invalidation on an empty cache entry still bumps screen_version.
    assert app_views.invalidate_screen('srv1', 'ui://app/a.html') == 0
    assert app_views.screen_version('srv1', 'ui://app/a.html') == 2

    # Server-wide invalidation (uri=None) evicts all entries for srv1 and leaves srv2 alone.
    app_views._html_cache[('srv1', 'ui://app/a.html')] = (time.monotonic(), '<h1>a2</h1>', {})
    evicted_all = app_views.invalidate_screen('srv1', None)
    assert evicted_all == 2
    assert ('srv1', 'ui://app/a.html') not in app_views._html_cache
    assert ('srv1', 'ui://app/b.html') not in app_views._html_cache
    assert ('srv2', 'ui://other/a.html') in app_views._html_cache
    assert app_views.screen_version('srv1', 'ui://app/a.html') == 3
    assert app_views.screen_version('srv1', 'ui://app/b.html') == 1
    assert app_views.screen_version('srv2', 'ui://other/a.html') == 0


async def test_routes_expose_screen_version_and_refetch_after_invalidation(views_env, monkeypatch):
    from cognitrix.api.routes import app_views as routes
    from cognitrix.common.security import AuthContext
    from cognitrix.mcp import app_views
    from cognitrix.models import User

    await User(name='Amos', email='amos@example.com', password='x' * 20).save()
    user = await User.find_one({'email': 'amos@example.com'})
    ctx = AuthContext(user=user)

    reads = []

    class FakeClient:
        async def read_resource(self, key, uri):
            reads.append((key, uri))
            return _html_resource(f'<h1>render-{len(reads)}</h1>')

    async def fake_conn(view):
        return FakeClient(), SimpleNamespace(key=view.server_id)

    monkeypatch.setattr(app_views, 'connection_for', fake_conn)

    view = await app_views.record(
        owner_id=str(user.id),
        server_id='srv-1',
        app_name='Board',
        tool_name='show_board',
        resource_uri='ui://board/main.html',
        arguments={},
        result={'content': []},
        agent_id='agent-1',
        session_id='sess-1',
    )

    listed = await routes.list_views('sess-1', ctx)
    assert len(listed) == 1
    assert listed[0]['screen_version'] == 0

    shown = await routes.get_view(str(view.id), ctx)
    assert shown['error'] is None
    assert shown['screen_version'] == 0
    assert len(reads) == 1

    # Second get_view hits cache without reading again.
    await routes.get_view(str(view.id), ctx)
    assert len(reads) == 1

    assert app_views.invalidate_screen('srv-1', 'ui://board/main.html') == 1

    listed_after = await routes.list_views('sess-1', ctx)
    assert listed_after[0]['screen_version'] == 1

    shown_after = await routes.get_view(str(view.id), ctx)
    assert shown_after['screen_version'] == 1
    assert len(reads) == 2


async def test_invalidate_screen_emits_app_view_refresh_to_active_chat_run(views_env, monkeypatch):
    from cognitrix.mcp import app_views
    from cognitrix.sessions import runs

    class FakeClient:
        async def read_resource(self, key, uri):
            return _html_resource('<h1>live</h1>')

    async def fake_conn(view):
        return FakeClient(), SimpleNamespace(key=view.server_id)

    monkeypatch.setattr(app_views, 'connection_for', fake_conn)

    view = app_views.AppView(
        id='view-42',
        owner_id='owner-1',
        agent_id='agent-1',
        session_id='sess-42',
        server_id='srv-9',
        app_name='Tasks',
        tool_name='show',
        resource_uri='ui://tasks/board.html',
    )

    await app_views.screen(view)
    assert ('owner-1', 'sess-42', 'view-42') in app_views._active_screens[('srv-9', 'ui://tasks/board.html')]

    # No active run: invalidate_screen must never raise.
    assert app_views.invalidate_screen('srv-9', 'ui://tasks/board.html') == 1

    # Start an active run and invalidate again (single URI, then server-wide).
    run = runs.start_run('owner-1', 'agent-1', 'sess-42')
    assert app_views.invalidate_screen('srv-9', 'ui://tasks/board.html') == 0
    assert run.events[-1] == {
        'type': 'app_view_refresh',
        'view_id': 'view-42',
        'server_id': 'srv-9',
        'resource_uri': 'ui://tasks/board.html',
        'screen_version': 2,
    }

    assert app_views.invalidate_screen('srv-9', None) == 0
    assert run.events[-1] == {
        'type': 'app_view_refresh',
        'view_id': 'view-42',
        'server_id': 'srv-9',
        'resource_uri': 'ui://tasks/board.html',
        'screen_version': 3,
    }

    # Finished run is not mutated and does not raise.
    run.finish({'type': 'turn_complete'})
    count_before = len(run.events)
    assert app_views.invalidate_screen('srv-9', 'ui://tasks/board.html') == 0
    assert len(run.events) == count_before


async def test_active_screens_bounded_at_64_and_ignores_empty_session(views_env, monkeypatch):
    from cognitrix.mcp import app_views

    key = ('srv-cap', 'ui://cap/view.html')
    app_views._html_cache[key] = (time.monotonic(), '<h1>cached</h1>', {})

    empty_session_view = app_views.AppView(
        id='v-empty',
        owner_id='u0',
        session_id='',
        server_id='srv-cap',
        resource_uri='ui://cap/view.html',
    )
    await app_views.screen(empty_session_view)
    assert key not in app_views._active_screens

    for i in range(70):
        v = app_views.AppView(
            id=f'v-{i}',
            owner_id='u1',
            session_id=f's-{i}',
            server_id='srv-cap',
            resource_uri='ui://cap/view.html',
        )
        await app_views.screen(v)

    assert len(app_views._active_screens[key]) == 64
    assert ('u1', 's-69', 'v-69') in app_views._active_screens[key]


async def test_screen_best_effort_subscribe_resource_on_cache_miss(views_env, monkeypatch):
    from cognitrix.mcp import app_views

    subscribed = []

    class SubscribingClient:
        async def read_resource(self, key, uri):
            return _html_resource('<p>hello</p>')

        async def subscribe_resource(self, key, uri):
            subscribed.append((key, uri))

    async def fake_conn(view):
        return SubscribingClient(), SimpleNamespace(key='conn-key-1')

    monkeypatch.setattr(app_views, 'connection_for', fake_conn)

    view = app_views.AppView(
        id='v-sub',
        owner_id='u1',
        session_id='s1',
        server_id='srv-sub',
        resource_uri='ui://sub/index.html',
    )

    html, _ui = await app_views.screen(view)
    assert html == '<p>hello</p>'
    assert subscribed == [('conn-key-1', 'ui://sub/index.html')]

    # Cache hit must not re-subscribe.
    await app_views.screen(view)
    assert subscribed == [('conn-key-1', 'ui://sub/index.html')]

    # Subscription errors must be swallowed without breaking screen().
    app_views._html_cache.clear()

    class FailingSubscribeClient:
        async def read_resource(self, key, uri):
            return _html_resource('<p>still works</p>')

        async def subscribe_resource(self, key, uri):
            raise RuntimeError('subscriptions not supported')

    async def failing_conn(v):
        return FailingSubscribeClient(), SimpleNamespace(key='conn-key-2')

    monkeypatch.setattr(app_views, 'connection_for', failing_conn)
    html2, _ui2 = await app_views.screen(view)
    assert html2 == '<p>still works</p>'

    # Clients without subscribe_resource also succeed cleanly.
    app_views._html_cache.clear()

    class PlainClient:
        async def read_resource(self, key, uri):
            return _html_resource('<p>plain</p>')

    async def plain_conn(v):
        return PlainClient(), SimpleNamespace(key='conn-key-3')

    monkeypatch.setattr(app_views, 'connection_for', plain_conn)
    html3, _ui3 = await app_views.screen(view)
    assert html3 == '<p>plain</p>'


async def test_invalidate_screen_ignores_unknown_non_ui_uris_and_bounds_versions(views_env, monkeypatch):
    from cognitrix.mcp import app_views

    # Unknown non-ui:// URIs must not pollute _screen_versions.
    assert app_views.invalidate_screen('srv-ext', 'file:///tmp/secret.txt') == 0
    assert app_views.invalidate_screen('srv-ext', 'https://example.com/feed') == 0
    assert ('srv-ext', 'file:///tmp/secret.txt') not in app_views._screen_versions
    assert ('srv-ext', 'https://example.com/feed') not in app_views._screen_versions
    assert app_views.screen_version('srv-ext', 'file:///tmp/secret.txt') == 0

    # A known/cached non-ui:// URI still invalidates normally.
    known_key = ('srv-ext', 'custom://panel/main')
    app_views._html_cache[known_key] = (time.monotonic(), '<p>ok</p>', {})
    assert app_views.invalidate_screen('srv-ext', 'custom://panel/main') == 1
    assert app_views.screen_version('srv-ext', 'custom://panel/main') == 1

    # Flooding unique ui:// URIs stays bounded at _MAX_SCREEN_VERSIONS, evicting oldest entries.
    app_views._screen_versions.clear()
    monkeypatch.setattr(app_views, '_MAX_SCREEN_VERSIONS', 8)
    for i in range(20):
        app_views.invalidate_screen('srv-flood', f'ui://flood/{i}.html')

    assert len(app_views._screen_versions) == 8
    assert ('srv-flood', 'ui://flood/0.html') not in app_views._screen_versions
    assert ('srv-flood', 'ui://flood/11.html') not in app_views._screen_versions
    assert ('srv-flood', 'ui://flood/19.html') in app_views._screen_versions
    assert app_views.screen_version('srv-flood', 'ui://flood/19.html') == 1
