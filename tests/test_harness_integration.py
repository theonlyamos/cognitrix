"""Wave 2 end-to-end integration tests for all 6 t3code harness adoptions wired
into ``harness.py``, ``harness_rpc.py``, ``harness_bridge.py``, ``cli_models.py``,
and ``api/routes/system.py``."""
from __future__ import annotations

import asyncio
import io
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cognitrix.common.folders import WRITE, Folder
from cognitrix.providers import (
    acp_protocol,
    acp_registry,
    cli_models,
    harness,
    harness_pool,
    harness_rpc,
    harness_steering,
    harness_summary,
)
from cognitrix.providers.harness_bridge import APPROVE_TOOL, Bridge
from cognitrix.questions.broker import QuestionTurnContext, question_turn_ctx, resolve_question
from cognitrix.questions.models import QuestionAnswer
from cognitrix.tools.utils import HostProcessMode


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    from cognitrix.config import settings

    data = tmp_path / 'data'
    data.mkdir()
    monkeypatch.setattr(settings, 'workdir', str(data))
    return data


@pytest.fixture(autouse=True)
def _clean_pool():
    harness_pool.pool.shutdown_all()
    yield
    harness_pool.pool.shutdown_all()


class _FakeWarmRpcProc:
    """In-memory bidirectional JSON-RPC process double that opts into warm pooling."""

    _poolable = True

    def __init__(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue, handler):
        self._loop = loop
        self._queue = queue
        self._handler = handler
        self._closed = False
        self.detached = False
        self.stderr_lines: list[str] = []
        self.exited = threading.Event()
        self.stdin_lock = threading.Lock()
        self.stdin = _FakeStdin(self._on_write)
        self.received: list[dict[str, Any]] = []

        self.errors: list[BaseException] = []

    def _on_write(self, data: bytes) -> None:
        if self._closed:
            return
        for raw_line in data.decode('utf-8').splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            msg = json.loads(raw_line)
            self.received.append(msg)
            try:
                self._handler(msg, self.send)
            except BaseException as exc:  # noqa: BLE001 - fail fast instead of hanging
                self.errors.append(exc)
                self.kill()
                raise

    def send(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        line = json.dumps(payload) + '\n'
        self._loop.call_soon_threadsafe(self._queue.put_nowait, line)

    def poll(self):
        return 0 if self._closed else None

    def wait(self, timeout=None):
        self._closed = True
        self.exited.set()
        return 0

    def kill(self):
        if not self._closed:
            self._closed = True
            self.exited.set()
            if not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._queue.put_nowait, None)


class _FakeStdin(io.RawIOBase):
    def __init__(self, on_write):
        self._on_write = on_write

    def write(self, b):
        raw = bytes(b)
        self._on_write(raw)
        return len(raw)

    def flush(self):
        pass


# ── 1. Warm Process Pool + Hot-Swappable Bridge + Drain Gate ─────────────────


@pytest.mark.asyncio
async def test_warm_pool_reuses_rpc_process_and_rebinds_bridge_across_turns(workdir, tmp_path, monkeypatch):
    """Two consecutive ACP turns reuse one warm subprocess and one loopback
    Bridge (hot-swapping its tool handlers between turns), unbind the bridge
    while idle, and drain cleanly when ``pool.begin_drain`` fires."""
    proj = tmp_path / 'proj'
    proj.mkdir()
    spawns: list[_FakeWarmRpcProc] = []
    init_calls = 0
    prompt_calls = 0
    bridge_starts = 0

    orig_start = Bridge.start

    async def counting_start(self):
        nonlocal bridge_starts
        bridge_starts += 1
        return await orig_start(self)

    monkeypatch.setattr(Bridge, 'start', counting_start)
    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/opencode')
    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        def handle(msg, send):
            nonlocal init_calls, prompt_calls
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                init_calls += 1
                send({'jsonrpc': '2.0', 'id': rid, 'result': {
                    'protocolVersion': 1,
                    'agentCapabilities': {
                        'sessionCapabilities': {'resume': {}},
                        'mcpCapabilities': {'http': True},
                    },
                }})
            elif method == 'session/new':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'warm-sess-1'}})
            elif method == 'session/resume':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': msg['params']['sessionId']}})
            elif method == 'session/prompt':
                prompt_calls += 1
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': 'warm-sess-1',
                    'update': {
                        'sessionUpdate': 'agent_message_chunk',
                        'content': {'type': 'text', 'text': f'Turn {prompt_calls} done.'},
                    },
                }})
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

        proc = _FakeWarmRpcProc(loop, queue, handle)
        spawns.append(proc)
        return proc

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    async def allow_all(_name, _params):
        return True, ''

    async def call_tool_1(name, args):
        return f't1:{name}', True

    async def call_tool_2(name, args):
        return f't2:{name}', True

    tool_defs = ({'type': 'function', 'function': {'name': 'Lookup', 'description': 'x', 'parameters': {'type': 'object', 'properties': {}}}},)
    llm = SimpleNamespace(provider='opencode', model='', harness_mode='ask')
    folder = (Folder(str(proj), WRITE, 'proj', True),)

    # Turn 1: cold start -> spawns 1 process & 1 bridge, then parks warm
    tok = harness.turn.set(harness.TurnInfo(
        session_id='chat-warm:agent-1',
        folders=folder,
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        tools=tool_defs,
        call_tool=call_tool_1,
        approve=allow_all,
    ))
    try:
        chunks1 = [r async for r in harness.stream(llm, [{'role': 'user', 'content': 'first'}])]
    finally:
        harness.turn.reset(tok)

    assert 'Turn 1 done.' in chunks1[-1].llm_response
    assert len(spawns) == 1
    assert bridge_starts == 1
    assert init_calls == 1
    assert harness_pool.pool.idle_count('/fake/opencode', key='opencode') == 1

    # While parked idle, the pooled bridge MUST be unbound (fail-closed)
    parked_entries = list(harness_pool.pool._entries.values())
    assert len(parked_entries) == 1
    assert parked_entries[0].bridge is not None
    assert not parked_entries[0].bridge.is_bound

    # Turn 2: warm hit -> reuses same subprocess AND same bridge without re-initializing
    tok = harness.turn.set(harness.TurnInfo(
        session_id='chat-warm:agent-1',
        folders=folder,
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        tools=tool_defs,
        call_tool=call_tool_2,
        approve=allow_all,
    ))
    try:
        chunks2 = [r async for r in harness.stream(
            llm,
            [
                {'role': 'user', 'content': 'first'},
                {'role': 'assistant', 'content': 'Turn 1 done.'},
                {'role': 'user', 'content': 'second'},
            ],
        )]
    finally:
        harness.turn.reset(tok)

    assert 'Turn 2 done.' in chunks2[-1].llm_response
    assert len(spawns) == 1, 'Expected warm process reuse (no second spawn)'
    assert bridge_starts == 1, 'Expected warm bridge reuse (no second bridge start)'
    assert init_calls == 1, 'Expected warm ACP process to skip duplicate initialize'
    assert harness_pool.pool.idle_count('/fake/opencode', key='opencode') == 1

    # Installation drain gate evicts idle pooled process immediately
    with harness_pool.pool.begin_drain('opencode', '/fake/opencode') as lease:
        assert lease.drained_idle == 1
        assert lease.active_count() == 0
        assert harness_pool.pool.idle_count('/fake/opencode', key='opencode') == 0
        assert spawns[0].poll() is not None


# ── 2. ACP v2 Async Turns + MCP-over-ACP + Elicitation + v1 Fallback ────────


@pytest.mark.asyncio
async def test_acp_v2_async_turn_mcp_over_acp_and_elicitation_end_to_end():
    """AcpTurn negotiates ACP v2 (info-shaped), routes MCP over ACP in-process
    with zero HTTP hop, handles elicitation/create via Ask User, and completes
    on async ``state_update: idle``."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    events: list[Any] = []
    tool_calls: list[tuple[str, dict[str, Any]]] = []
    asked_specs: list[Any] = []

    async def fake_call_tool(name: str, args: dict[str, Any]):
        tool_calls.append((name, args))
        return f'lookup:{args.get("query")}', True

    async def fake_ask(spec):
        asked_specs.append(spec)
        first_opt = spec.options[0].id if spec.options else None
        return QuestionAnswer(
            status='answered',
            answer_type='option' if first_opt else 'text',
            option_id=first_opt,
            text='staging',
        )

    mcp_bridge = acp_protocol.McpOverAcpBridge(
        tools=[{
            'name': 'Lookup',
            'source_name': 'Lookup',
            'description': 'Search docs',
            'input_schema': {'type': 'object', 'properties': {'query': {'type': 'string'}}},
        }],
        call_tool=fake_call_tool,
    )

    def handle(msg, send):
        method = msg.get('method')
        rid = msg.get('id')
        if method == 'initialize':
            assert msg['params']['protocolVersion'] == 2
            assert msg['params']['capabilities']['mcpOverAcp'] is True
            send({'jsonrpc': '2.0', 'id': rid, 'result': {
                'protocolVersion': 2,
                'info': {'name': 'v2-agent', 'version': '2.0.0'},
                'capabilities': {
                    'session': {'resume': True},
                    'mcp': {'acp': True, 'http': True},
                    'elicitation': {'form': True},
                },
            }})
        elif method == 'session/new':
            # Verify cognitrix server was rewritten to type='acp'
            servers = msg['params']['mcpServers']
            assert any(s.get('type') == 'acp' and s.get('name') == 'cognitrix' for s in servers)
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'v2-sess-1'}})
        elif method == 'session/prompt':
            # Async v2 acceptance: returns {accepted: true} immediately
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'accepted': True, 'turnId': 't-1'}})
            # Drive MCP-over-ACP connect -> message -> disconnect + elicitation
            send({'jsonrpc': '2.0', 'id': 501, 'method': 'mcp/connect', 'params': {'name': 'cognitrix'}})
        elif rid == 501:
            conn_id = msg['result']['connectionId']
            send({'jsonrpc': '2.0', 'id': 502, 'method': 'mcp/message', 'params': {
                'connectionId': conn_id,
                'message': {
                    'jsonrpc': '2.0',
                    'id': 1,
                    'method': 'tools/call',
                    'params': {'name': 'Lookup', 'arguments': {'query': 'deploy'}},
                },
            }})
            proc._conn_id = conn_id  # type: ignore[attr-defined]
        elif rid == 502:
            resp = msg['result']['response']
            assert resp['result']['content'][0]['text'] == 'lookup:deploy'
            send({'jsonrpc': '2.0', 'id': 503, 'method': 'mcp/disconnect', 'params': {
                'connectionId': proc._conn_id,  # type: ignore[attr-defined]
            }})
        elif rid == 503:
            send({'jsonrpc': '2.0', 'id': 504, 'method': 'elicitation/create', 'params': {
                'message': 'Pick deployment target',
                'requestedSchema': {
                    'type': 'object',
                    'properties': {'target': {'type': 'string', 'enum': ['staging', 'prod']}},
                    'required': ['target'],
                },
            }})
        elif rid == 504:
            assert msg['result'] == {'action': 'accept', 'content': {'target': 'staging'}}
            send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                'sessionId': 'v2-sess-1',
                'update': {
                    'sessionUpdate': 'agent_message_chunk',
                    'content': {'type': 'text', 'text': 'Deployed to staging.'},
                },
            }})
            send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                'sessionId': 'v2-sess-1',
                'update': {
                    'sessionUpdate': 'state_update',
                    'state': 'idle',
                    'stopReason': 'end_turn',
                    'usage': {'inputTokens': 50, 'outputTokens': 12},
                },
            }})

    proc = _FakeWarmRpcProc(loop, q, handle)
    driver = harness_rpc.AcpTurn(
        key='acp:v2-agent',
        label='V2 Agent',
        emit=events.extend,
        approve=None,
        lent=frozenset({'Lookup'}),
        event_type=harness.Event,
        mcp_bridge=mcp_bridge,
        ask_question=fake_ask,
        enable_mcp_over_acp=True,
    )
    peer = harness_rpc.Peer(proc, q, on_request=driver.on_request, on_notification=driver.on_notification)
    reader = loop.create_task(peer.run())
    try:
        await driver.run(
            peer,
            cwd='/tmp',
            extra_dirs=[],
            model='',
            resume=None,
            text='deploy',
            full_text='deploy',
            mcp_servers=[{'type': 'http', 'name': 'cognitrix', 'url': 'http://127.0.0.1:9/mcp/x', 'headers': []}],
        )
    finally:
        proc.kill()
        await asyncio.gather(reader, return_exceptions=True)

    assert driver.acp_generation == acp_protocol.ACP_V2
    assert tool_calls == [('Lookup', {'query': 'deploy'})]
    assert len(asked_specs) == 1
    assert any(e.text == 'Deployed to staging.' for e in events)
    assert any(e.usage and e.usage['prompt_tokens'] == 50 for e in events)


@pytest.mark.asyncio
async def test_acp_strict_v1_fallback_when_v2_initialize_rejected():
    """If a strict ACP v1 agent rejects protocolVersion=2 with RpcError,
    AcpTurn retries initialize once with strict v1 params and completes."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    init_versions: list[int] = []
    events: list[Any] = []

    def handle(msg, send):
        method = msg.get('method')
        rid = msg.get('id')
        if method == 'initialize':
            ver = msg['params']['protocolVersion']
            init_versions.append(ver)
            if ver == 2:
                send({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32602, 'message': 'Unsupported protocolVersion 2'}})
            else:
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': 1, 'agentCapabilities': {}}})
        elif method == 'session/new':
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'strict-v1'}})
        elif method == 'session/prompt':
            send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                'sessionId': 'strict-v1',
                'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'v1 ok'}},
            }})
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

    proc = _FakeWarmRpcProc(loop, q, handle)
    driver = harness_rpc.AcpTurn(key='opencode', label='OpenCode', emit=events.extend, approve=None, event_type=harness.Event)
    peer = harness_rpc.Peer(proc, q, on_request=driver.on_request, on_notification=driver.on_notification)
    reader = loop.create_task(peer.run())
    try:
        await driver.run(
            peer, cwd='/tmp', extra_dirs=[], model='', resume=None,
            text='hi', full_text='hi', mcp_servers=[],
        )
    finally:
        proc.kill()
        await asyncio.gather(reader, return_exceptions=True)

    assert init_versions == [2, 1]
    assert driver.acp_generation == acp_protocol.ACP_V1
    assert any(e.text == 'v1 ok' for e in events)


# ── 3. Custom acp:<id> Harness End-to-End ───────────────────────────────────


@pytest.mark.asyncio
async def test_custom_acp_harness_end_to_end_and_cli_models(workdir, tmp_path, monkeypatch):
    """Saving a custom ACP harness wires it into harness.is_harness, get_harness,
    rpc_command, stream(), and cli_models.fetch()."""
    fake_bin = tmp_path / 'my-acp-cli'
    fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_bin.chmod(0o755)

    saved = acp_registry.save_custom_harness({
        'id': 'goose-local',
        'label': 'Goose Local',
        'command': str(fake_bin),
        'args': ['acp', '--stdio'],
        'env': {'GOOSE_SECRET': 'shh-token'},
        'models': ['goose-default'],
    })
    assert saved.provider_key == 'acp:goose-local'
    assert harness.is_harness('acp:goose-local')
    assert harness.harness_key('acp:goose-local') == 'acp:goose-local'
    assert harness.find_program('acp:goose-local') == str(fake_bin)
    spec = harness.get_harness('acp:goose-local')
    assert spec is not None and spec.label == 'Goose Local'

    argv, env_extra, servers = harness.rpc_command(
        'acp:goose-local',
        str(fake_bin),
        model='goose-default',
        effort='',
        cwd=str(tmp_path),
        tools_url='http://127.0.0.1:9999/mcp/tok',
        extra_dirs=[],
    )
    assert argv == [str(fake_bin), 'acp', '--stdio']
    assert env_extra['GOOSE_SECRET'] == 'shh-token'
    assert servers[0]['url'] == 'http://127.0.0.1:9999/mcp/tok'

    # Verify cli_models.fetch() resolves custom ACP harness via _acp
    seen_acp_calls: list[tuple[list[str], Any, str]] = []

    def _fake_acp(a, env_extra=None, auth_method=''):
        seen_acp_calls.append((list(a), env_extra, auth_method))
        return [('goose-1', 'Goose 1')]

    monkeypatch.setattr(cli_models, '_acp', _fake_acp)
    listed = cli_models.fetch('acp:goose-local')
    assert list(listed.models) == ['goose-1']
    assert len(seen_acp_calls) == 1
    assert seen_acp_calls[0][1] == {'GOOSE_SECRET': 'shh-token'}


# ── 4. Native Elicitation: Codex + Claude Code AskUserQuestion ──────────────


@pytest.mark.asyncio
async def test_codex_elicitation_wired_to_ask_user_and_declines_without_channel():
    """CodexTurn bridges mcpServer/elicitation/request to Ask User when active,
    and falls back to clean decline when no question channel is set."""
    asked = []

    async def fake_ask(spec):
        asked.append(spec)
        return QuestionAnswer(status='answered', answer_type='text', option_id=None, text='my-value')

    driver_with_ask = harness_rpc.CodexTurn(
        label='Codex', emit=lambda _e: None, approve=None, event_type=harness.Event, ask_question=fake_ask,
    )
    res = await driver_with_ask.on_request('mcpServer/elicitation/request', {
        'message': 'Enter API endpoint',
        'requestedSchema': {
            'type': 'object',
            'properties': {'endpoint': {'type': 'string'}},
            'required': ['endpoint'],
        },
    })
    assert res == {'action': 'accept', 'content': {'endpoint': 'my-value'}}
    assert len(asked) == 1

    # Without an active question channel, declines cleanly
    driver_no_channel = harness_rpc.CodexTurn(
        label='Codex', emit=lambda _e: None, approve=None, event_type=harness.Event,
    )
    declined = await driver_no_channel.on_request('mcpServer/elicitation/request', {
        'message': 'Enter API endpoint',
        'requestedSchema': {'type': 'object', 'properties': {'endpoint': {'type': 'string'}}},
    })
    assert declined == {'action': 'decline', 'content': None}


@pytest.mark.asyncio
async def test_claude_ask_user_question_bridged_through_mcp_approve_tool():
    """When Claude Code sends AskUserQuestion to Bridge's approve tool inside an
    interactive question turn, Bridge intercepts it via harness_questions and
    returns updatedInput with the user's answers."""
    import contextvars

    import httpx

    emitted: list[dict[str, Any]] = []

    async def emit(event: dict[str, Any]) -> None:
        emitted.append(event)
        if event.get('type') == 'question_request':
            # Resolve asynchronously with option 1 ('PostgreSQL')
            asyncio.get_running_loop().create_task(resolve_question(
                event['request_id'],
                user_key='u1',
                action='answer',
                option_id='opt_1',
            ))

    async def fallback_approve(_name, _params):
        raise AssertionError('AskUserQuestion should be handled by Ask User, not fallback_approve')

    qtok = question_turn_ctx.set(QuestionTurnContext(
        emit=emit, session_id='s1', stream_id='st1', user_key='u1',
    ))
    try:
        bridge = await Bridge(
            tools=[],
            approve=fallback_approve,
            context=contextvars.copy_context(),
        ).start()
    finally:
        question_turn_ctx.reset(qtok)

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                bridge.url,
                headers={'Accept': 'application/json, text/event-stream'},
                json={
                    'jsonrpc': '2.0',
                    'id': 1,
                    'method': 'tools/call',
                    'params': {
                        'name': APPROVE_TOOL,
                        'arguments': {
                            'tool_name': 'AskUserQuestion',
                            'input': {
                                'questions': [{
                                    'question': 'Which database?',
                                    'header': 'DB',
                                    'options': [
                                        {'label': 'PostgreSQL', 'description': 'Relational'},
                                        {'label': 'SQLite', 'description': 'Embedded'},
                                    ],
                                }],
                            },
                        },
                    },
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        payload = json.loads(body['result']['content'][0]['text'])
        assert payload['behavior'] == 'allow'
        assert payload['updatedInput']['answers'] == {'Which database?': 'PostgreSQL'}
        assert any(e.get('type') == 'question_request' for e in emitted)
    finally:
        await bridge.stop()


# ── 5. Native Mid-Turn Steering Policies (agy >= 1.5, Copilot, Claude) ──────


@pytest.mark.asyncio
async def test_agy_1_5_concurrent_steer_without_cancel_while_tool_running():
    """Antigravity CLI >= 1.5.0 steers via concurrent session/prompt without
    emitting session/cancel, even while a tool call is active."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    events: list[Any] = []
    sent_methods: list[str] = []

    def handle(msg, send):
        method = msg.get('method')
        if method:
            sent_methods.append(method)
        rid = msg.get('id')
        if method == 'session/prompt':
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

    proc = _FakeWarmRpcProc(loop, q, handle)
    driver = harness_rpc.AcpTurn(
        key='antigravity-cli',
        label='Antigravity CLI',
        emit=events.extend,
        approve=None,
        event_type=harness.Event,
        cli_version='1.5.2',
    )
    peer = harness_rpc.Peer(proc, q, on_request=driver.on_request, on_notification=driver.on_notification)
    reader = loop.create_task(peer.run())
    try:
        driver.peer = peer
        driver.session_id = 'agy-s1'
        driver._prompting = True
        driver._calls['tc-1'] = {'kind': 'execute', 'title': 'pytest', 'raw': {}}
        assert driver.can_steer() is True
        ok = await driver.steer('focus on auth module', timeout=5)
        assert ok is True
        assert 'session/prompt' in sent_methods
        assert 'session/cancel' not in sent_methods
        assert any(e.steer_ack == 'focus on auth module' for e in events)
    finally:
        proc.kill()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.asyncio
async def test_copilot_defers_steering_when_subagent_active():
    """Copilot CLI refuses mid-turn cancel when a subagent call is active so
    background subagents are not destructively dropped."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    sent_methods: list[str] = []

    proc = _FakeWarmRpcProc(loop, q, lambda msg, _s: sent_methods.append(str(msg.get('method') or '')))
    driver = harness_rpc.AcpTurn(
        key='copilot-cli',
        label='GitHub Copilot CLI',
        emit=lambda _e: None,
        approve=None,
        event_type=harness.Event,
    )
    peer = harness_rpc.Peer(proc, q)
    driver.peer = peer
    driver.session_id = 'cop-s1'
    driver._prompting = True
    driver._calls['tc-sub'] = {'kind': 'subagent', 'title': 'Task: research auth', 'raw': {}}

    assert driver.can_steer() is False
    assert await driver.steer('change direction', timeout=1) is False
    assert 'session/cancel' not in sent_methods


def test_claude_slash_command_policy_defers_commands_and_allows_paths():
    """Claude Code steering policy defers /compact while allowing /etc/hosts."""
    assert harness_steering.resolve_steering_policy('claude-code', text='/compact').strategy == (
        harness_steering.SteeringStrategy.DEFER_TO_NEXT_TURN
    )
    path_decision = harness_steering.resolve_steering_policy('claude-code', text='/etc/hosts check it')
    assert path_decision.strategy == harness_steering.SteeringStrategy.STREAM_STDIN
    assert path_decision.client_composed is True


# ── 6. Surface Coverage Delegation ──────────────────────────────────────────


def test_harness_background_summarize_delegates_to_harness_summary():
    """harness.py delegates background summary policy to harness_summary."""
    assert harness.BACKGROUND_SUMMARY_HARNESSES == harness_summary.BACKGROUND_SUMMARY_HARNESSES
    assert harness.BACKGROUND_SUMMARY_HARNESSES == frozenset({'claude-code', 'opencode'})
    for excluded in ('codex', 'copilot-cli', 'antigravity-cli'):
        ok, reason = harness.can_background_summarize(excluded)
        assert ok is False
        assert reason
        assert harness.build_background_summary_command(excluded, '/fake/bin', model='', cwd='/tmp') is None


# ── 7. PR #388 Review Regression Tests ───────────────────────────────────────


def test_custom_acp_provider_consumers_use_dynamic_lookup(workdir, tmp_path, monkeypatch):
    """Enabled custom ``acp:<id>`` harnesses work across session approver
    creation, background fallback/CLI target selection, backup/arena labels,
    and agent admin without raising KeyError on ``HARNESSES[...]``."""
    from cognitrix.arena import service as arena_service
    from cognitrix.providers import backup, side
    from cognitrix.tools import agent_admin

    script = tmp_path / 'my-custom-acp.py'
    script.write_text('#!/usr/bin/env python3\n', encoding='utf-8')
    script.chmod(0o755)
    monkeypatch.setattr(acp_registry, 'resolve_program_command', lambda cmd: str(script))

    acp_registry.save_custom_harness({
        'id': 'my-custom',
        'label': 'My Custom Agent',
        'command': str(script),
        'args': ['--acp'],
        'models': ['custom-m1'],
        'enabled': True,
    })

    key = 'acp:my-custom'
    assert harness.is_harness(key) is True
    assert key not in harness.HARNESSES
    assert harness.harness_label(key) == 'My Custom Agent'
    assert key in harness.all_harnesses()
    assert backup.provider_label(key) == 'My Custom Agent'
    assert arena_service.model_label(key, 'custom-m1') == ('My Custom Agent · custom-m1', 'Coding agent CLI')

    llm = SimpleNamespace(provider=key, model='custom-m1', backup_provider='none', backup_model='')
    candidates, why = side.background_candidates(llm, rules={'only': ['__none__']})
    assert candidates == []
    assert 'My Custom Agent' in why

    target, cli_why = side.background_cli_target(llm, rules={})
    assert target is None
    assert 'My Custom Agent' in cli_why

    # Agent admin helper uses dynamic lookup rather than HARNESSES[key].
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness, 'cannot_run_here', lambda _k: '')
    res = agent_admin._harness_llm({'provider': key, 'model': ''}, creator=None)
    assert res.status == 'error'
    assert 'My Custom Agent' in res.text


@pytest.mark.asyncio
async def test_warm_pool_does_not_reuse_codex_across_fast_mode_toggle(workdir, tmp_path, monkeypatch):
    """Toggling Codex fast mode changes startup argv (``-c service_tier=fast``)
    and therefore changes ``PoolKey.argv_hash``, preventing reuse of a warm
    process launched with the opposite tier."""
    proj = tmp_path / 'proj'
    proj.mkdir()
    spawned_argvs: list[list[str]] = []

    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/codex')
    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        spawned_argvs.append(list(argv))

        def handle(msg, send):
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                send({'id': rid, 'result': {}})
            elif method == 'thread/start':
                send({'id': rid, 'result': {'thread': {'id': 'codex-t1'}}})
            elif method == 'thread/resume':
                send({'id': rid, 'result': {'thread': {'id': 'codex-t1'}}})
            elif method == 'turn/start':
                send({'id': rid, 'result': {'turn': {'id': 'turn-1'}}})
                send({'method': 'item/completed', 'params': {'item': {'id': 'm1', 'type': 'agentMessage', 'text': 'ok'}}})
                send({'method': 'turn/completed', 'params': {'turn': {'id': 'turn-1', 'status': 'completed'}}})

        return _FakeWarmRpcProc(loop, queue, handle)

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    async def allow_all(_name, _params):
        return True, ''

    async def _run_turn(fast: bool) -> str:
        llm = SimpleNamespace(provider='codex', model='gpt-5.4', harness_mode='ask', fast_mode=fast)
        tok = harness.turn.set(harness.TurnInfo(
            session_id='codex-fast-session',
            folders=(Folder(str(proj), WRITE, 'proj', True),),
            host_process_mode=HostProcessMode.TRUSTED_LOCAL,
            approve=allow_all,
        ))
        try:
            chunks = [r async for r in harness.stream(llm, [{'role': 'user', 'content': 'hi'}])]
        finally:
            harness.turn.reset(tok)
        return chunks[-1].llm_response

    assert 'ok' in await _run_turn(fast=False)
    assert len(spawned_argvs) == 1
    assert 'service_tier=fast' not in spawned_argvs[0]

    # Toggling fast mode ON must spawn a new process with service_tier=fast.
    assert 'ok' in await _run_turn(fast=True)
    assert len(spawned_argvs) == 2
    assert 'service_tier=fast' in spawned_argvs[1]

    # A second fast=True turn reuses the warm fast process.
    assert 'ok' in await _run_turn(fast=True)
    assert len(spawned_argvs) == 2

    # Toggling fast mode back OFF reuses the non-fast process (never the fast one).
    assert 'ok' in await _run_turn(fast=False)
    assert len(spawned_argvs) == 2


@pytest.mark.asyncio
async def test_warm_pool_does_not_reuse_custom_acp_when_args_change(workdir, tmp_path, monkeypatch):
    """Updating a custom ACP harness's ``args`` changes ``PoolKey.argv_hash``
    so the pool spawns a new process with the updated arguments."""
    proj = tmp_path / 'proj'
    proj.mkdir()
    script = tmp_path / 'custom-arg-acp.py'
    script.write_text('#!/usr/bin/env python3\n', encoding='utf-8')
    script.chmod(0o755)

    spawned_argvs: list[list[str]] = []
    monkeypatch.setattr(acp_registry, 'resolve_program_command', lambda cmd: str(script))
    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        spawned_argvs.append(list(argv))

        def handle(msg, send):
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {
                    'protocolVersion': 1,
                    'agentCapabilities': {'mcpCapabilities': {'http': True}},
                }})
            elif method == 'session/new':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's-arg-1'}})
            elif method == 'session/prompt':
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': 's-arg-1',
                    'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'done'}},
                }})
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

        return _FakeWarmRpcProc(loop, queue, handle)

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    async def allow_all(_name, _params):
        return True, ''

    async def _run_turn() -> str:
        llm = SimpleNamespace(provider='acp:arg-test', model='default', harness_mode='ask')
        tok = harness.turn.set(harness.TurnInfo(
            session_id='acp-arg-session',
            folders=(Folder(str(proj), WRITE, 'proj', True),),
            host_process_mode=HostProcessMode.TRUSTED_LOCAL,
            approve=allow_all,
        ))
        try:
            chunks = [r async for r in harness.stream(llm, [{'role': 'user', 'content': 'hi'}])]
        finally:
            harness.turn.reset(tok)
        return chunks[-1].llm_response

    acp_registry.save_custom_harness({
        'id': 'arg-test',
        'label': 'Arg Test',
        'command': str(script),
        'args': ['--acp', '--mode=a'],
        'enabled': True,
    })
    assert 'done' in await _run_turn()
    assert len(spawned_argvs) == 1
    assert '--mode=a' in spawned_argvs[0]

    # Updating args must miss the warm pool and launch with --mode=b.
    acp_registry.save_custom_harness({
        'id': 'arg-test',
        'label': 'Arg Test',
        'command': str(script),
        'args': ['--acp', '--mode=b'],
        'enabled': True,
    })
    assert 'done' in await _run_turn()
    assert len(spawned_argvs) == 2
    assert '--mode=b' in spawned_argvs[1]


@pytest.mark.asyncio
async def test_warm_antigravity_turn_restores_cli_version_from_cached_caps(workdir, tmp_path, monkeypatch):
    """On warm Antigravity reuse where ``initialized_caps`` is passed without
    ``cli_version``, ``AcpTurn`` restores ``cli_version`` from
    ``initialized_caps.agent_version`` so concurrent steering is preserved."""
    proj = tmp_path / 'proj'
    proj.mkdir()
    drivers_seen: list[harness_rpc.AcpTurn] = []
    init_calls = 0

    orig_driver_for = harness_rpc.driver_for

    def spy_driver_for(*args, **kwargs):
        d = orig_driver_for(*args, **kwargs)
        drivers_seen.append(d)
        return d

    monkeypatch.setattr(harness_rpc, 'driver_for', spy_driver_for)
    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/agy')
    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        def handle(msg, send):
            nonlocal init_calls
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                init_calls += 1
                send({'jsonrpc': '2.0', 'id': rid, 'result': {
                    'protocolVersion': 1,
                    'agentInfo': {'name': 'antigravity', 'version': '1.5.2'},
                    'agentCapabilities': {
                        'loadSession': True,
                        'mcpCapabilities': {'http': True},
                    },
                }})
            elif method in ('session/new', 'session/load'):
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'agy-warm-1'}})
            elif method == 'session/prompt':
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': 'agy-warm-1',
                    'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'hi'}},
                }})
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

        return _FakeWarmRpcProc(loop, queue, handle)

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    async def allow_all(_name, _params):
        return True, ''

    async def _run_turn() -> str:
        llm = SimpleNamespace(provider='antigravity-cli', model='', harness_mode='ask')
        tok = harness.turn.set(harness.TurnInfo(
            session_id='agy-warm-session',
            folders=(Folder(str(proj), WRITE, 'proj', True),),
            host_process_mode=HostProcessMode.TRUSTED_LOCAL,
            approve=allow_all,
        ))
        try:
            chunks = [r async for r in harness.stream(llm, [{'role': 'user', 'content': 'ping'}])]
        finally:
            harness.turn.reset(tok)
        return chunks[-1].llm_response

    assert 'hi' in await _run_turn()
    assert 'hi' in await _run_turn()
    assert init_calls == 1, 'second turn should reuse the warm process without re-initializing'
    assert len(drivers_seen) == 2

    warm_driver = drivers_seen[1]
    assert warm_driver.cli_version == '1.5.2'
    warm_driver._calls['tc-1'] = {'kind': 'execute', 'title': 'ls', 'raw': {}}
    assert warm_driver._steering_decision().strategy == harness_steering.SteeringStrategy.CONCURRENT_PROMPT


# ── 8. PR #388 Audit Regression Tests (H2, H3, H7a, H8, H9a/b, H10, H11, M6, M10, M11) ─


@pytest.mark.asyncio
async def test_h7a_acp_v2_failed_state_update_records_error_and_fails_open_tool_cards(
    workdir, tmp_path, monkeypatch
):
    """H7a [Codex P2]: ACP v2 ``state_update: failed`` produces ``stopReason == 'error'``;
    ``AcpTurn._run()`` raises ``RpcError`` so ``harness.stream()`` reports failure
    and closes unfinished tool cards as ``error`` rather than ``done``."""
    proj = tmp_path / 'proj'
    proj.mkdir()
    shown_cards: list[dict[str, Any]] = []

    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/v2-acp')
    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        def handle(msg, send):
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {
                    'protocolVersion': 2,
                    'info': {'name': 'v2-fail', 'version': '2.0.0'},
                    'capabilities': {'session': {}},
                }})
            elif method == 'session/new':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'fail-sess-1'}})
            elif method == 'session/prompt':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'accepted': True, 'turnId': 't-err'}})
                # Open a tool card and leave it unfinished before failing the turn.
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': 'fail-sess-1',
                    'update': {
                        'sessionUpdate': 'tool_call',
                        'toolCallId': 'tc-open',
                        'kind': 'execute',
                        'title': 'pytest',
                        'status': 'in_progress',
                        'rawInput': {'command': 'pytest'},
                    },
                }})
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': 'fail-sess-1',
                    'update': {
                        'sessionUpdate': 'state_update',
                        'state': 'failed',
                        'error': {'message': 'Backend model crashed'},
                    },
                }})

        return _FakeWarmRpcProc(loop, queue, handle)

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    async def allow_all(_name, _params):
        return True, ''

    async def show_tool(card):
        shown_cards.append(dict(card))

    llm = SimpleNamespace(provider='opencode', model='', harness_mode='ask')
    tok = harness.turn.set(harness.TurnInfo(
        session_id='chat-h7a',
        folders=(Folder(str(proj), WRITE, 'proj', True),),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        approve=allow_all,
        show_tool=show_tool,
    ))
    try:
        chunks = [r async for r in harness.stream(llm, [{'role': 'user', 'content': 'run tests'}])]
    finally:
        harness.turn.reset(tok)

    assert chunks[-1].error is not None
    assert 'Backend model crashed' in chunks[-1].error
    final_cards = [c for c in shown_cards if c['status'] != 'started']
    assert final_cards, f'Expected final card update, got: {shown_cards}'
    assert all(c['status'] == 'error' for c in final_cards)


@pytest.mark.asyncio
async def test_h8_concurrent_prompt_non_blocking_awaits_late_output_and_usage():
    """H8 [Codex P2 + Reviewer]: CONCURRENT_PROMPT launches a tracked task
    without blocking ``steer()``, and ``AcpTurn._run()`` awaits it before exiting
    so late streamed chunks, usage, and stopReason are preserved."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    events: list[Any] = []
    main_rid_box: list[Any] = []
    steer_rid_box: list[Any] = []
    main_started = asyncio.Event()
    steer_received = asyncio.Event()

    def handle(msg, send):
        method = msg.get('method')
        rid = msg.get('id')
        if method == 'initialize':
            send({'jsonrpc': '2.0', 'id': rid, 'result': {
                'protocolVersion': 1,
                'agentInfo': {'name': 'antigravity', 'version': '1.5.2'},
                'agentCapabilities': {},
            }})
        elif method == 'session/new':
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'agy-conc-1'}})
        elif method == 'session/prompt':
            prompt_text = msg['params']['prompt'][0]['text']
            if prompt_text == 'main prompt':
                main_rid_box.append((rid, send))
                loop.call_soon_threadsafe(main_started.set)
            else:
                steer_rid_box.append((rid, send))
                loop.call_soon_threadsafe(steer_received.set)

    proc = _FakeWarmRpcProc(loop, q, handle)
    driver = harness_rpc.AcpTurn(
        key='antigravity-cli',
        label='Antigravity CLI',
        emit=events.extend,
        approve=None,
        event_type=harness.Event,
    )
    peer = harness_rpc.Peer(proc, q, on_request=driver.on_request, on_notification=driver.on_notification)
    reader = loop.create_task(peer.run())
    run_task = loop.create_task(driver.run(
        peer, cwd='/tmp', extra_dirs=[], model='', resume=None,
        text='main prompt', full_text='main prompt', mcp_servers=[],
    ))
    try:
        await asyncio.wait_for(main_started.wait(), timeout=2)
        await asyncio.sleep(0.02)
        assert driver.can_steer() is True

        # Steer MUST return True quickly even though the steered prompt has not replied yet.
        ok = await asyncio.wait_for(driver.steer('steered follow-up', timeout=5), timeout=0.5)
        assert ok is True
        await asyncio.wait_for(steer_received.wait(), timeout=2)
        assert any(e.steer_ack == 'steered follow-up' for e in events)

        # Finish the main prompt BEFORE the steered prompt finishes.
        main_rid, send = main_rid_box[0]
        send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
            'sessionId': 'agy-conc-1',
            'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'main reply. '}},
        }})
        send({'jsonrpc': '2.0', 'id': main_rid, 'result': {
            'stopReason': 'end_turn', 'usage': {'inputTokens': 10, 'outputTokens': 5},
        }})
        await asyncio.sleep(0.05)
        # Turn MUST still be running while the concurrent steered prompt is in flight.
        assert not run_task.done()

        # Now complete the concurrent steered prompt with late text + usage + max_tokens.
        steer_rid, s_send = steer_rid_box[0]
        s_send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
            'sessionId': 'agy-conc-1',
            'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'steered reply.'}},
        }})
        s_send({'jsonrpc': '2.0', 'id': steer_rid, 'result': {
            'stopReason': 'max_tokens', 'usage': {'inputTokens': 20, 'outputTokens': 8},
        }})
        await asyncio.wait_for(run_task, timeout=2)
    finally:
        if not run_task.done():
            run_task.cancel()
            await asyncio.gather(run_task, return_exceptions=True)
        proc.kill()
        await asyncio.gather(reader, return_exceptions=True)

    full_text = ''.join(e.text for e in events if e.text)
    assert 'main reply.' in full_text
    assert 'steered reply.' in full_text
    assert 'length limit' in full_text
    usages = [e.usage for e in events if e.usage]
    assert len(usages) == 2
    assert sum(u['prompt_tokens'] for u in usages) == 30


@pytest.mark.asyncio
async def test_h8_acp_steer_rpc_error_sets_no_steering_to_prevent_retry_storms():
    """H8: Immediate RpcError on CONCURRENT_PROMPT or NATIVE_STEER_RPC sets
    ``_no_steering = True`` so ``can_steer()`` returns False instead of retry-storming."""
    loop = asyncio.get_running_loop()

    # 1) CONCURRENT_PROMPT rejection
    q1: asyncio.Queue = asyncio.Queue()
    calls_1: list[str] = []

    def handle_err(msg, send):
        calls_1.append(str(msg.get('method') or ''))
        send({'jsonrpc': '2.0', 'id': msg.get('id'), 'error': {'code': -32601, 'message': 'busy'}})

    proc1 = _FakeWarmRpcProc(loop, q1, handle_err)
    d1 = harness_rpc.AcpTurn(
        key='antigravity-cli', label='agy', emit=lambda _e: None, approve=None,
        event_type=harness.Event, cli_version='1.5.2',
    )
    peer1 = harness_rpc.Peer(proc1, q1, on_request=d1.on_request, on_notification=d1.on_notification)
    r1 = loop.create_task(peer1.run())
    try:
        d1.peer = peer1
        d1.session_id = 's1'
        d1._prompting = True
        assert d1.can_steer() is True
        assert await d1.steer('hi', timeout=2) is False
        assert d1._no_steering is True
        assert d1.can_steer() is False
    finally:
        proc1.kill()
        await asyncio.gather(r1, return_exceptions=True)

    # 2) NATIVE_STEER_RPC rejection
    q2: asyncio.Queue = asyncio.Queue()
    proc2 = _FakeWarmRpcProc(loop, q2, handle_err)
    d2 = harness_rpc.AcpTurn(
        key='opencode', label='OpenCode', emit=lambda _e: None, approve=None,
        event_type=harness.Event, raw_init_result={'capabilities': {'session': {'steer': True}}},
    )
    peer2 = harness_rpc.Peer(proc2, q2, on_request=d2.on_request, on_notification=d2.on_notification)
    r2 = loop.create_task(peer2.run())
    try:
        d2.peer = peer2
        d2.session_id = 's2'
        d2._prompting = True
        assert d2.can_steer() is True
        assert await d2.steer('hi', timeout=2) is False
        assert d2._no_steering is True
        assert d2.can_steer() is False
    finally:
        proc2.kill()
        await asyncio.gather(r2, return_exceptions=True)


@pytest.mark.asyncio
async def test_h9b_acp_native_steer_uses_underscore_session_steer_when_advertised():
    """H9b: ACP v2 agent advertising only ``_session/steer`` under
    ``capabilities.session`` receives ``_session/steer`` instead of ``session/steer``."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    sent_methods: list[str] = []
    events: list[Any] = []

    def handle(msg, send):
        sent_methods.append(str(msg.get('method') or ''))
        send({'jsonrpc': '2.0', 'id': msg.get('id'), 'result': {'ok': True}})

    proc = _FakeWarmRpcProc(loop, q, handle)
    driver = harness_rpc.AcpTurn(
        key='acp:kiro',
        label='Kiro',
        emit=events.extend,
        approve=None,
        event_type=harness.Event,
        raw_init_result={'capabilities': {'session': {'_session/steer': {}}}},
    )
    peer = harness_rpc.Peer(proc, q, on_request=driver.on_request, on_notification=driver.on_notification)
    reader = loop.create_task(peer.run())
    try:
        driver.peer = peer
        driver.session_id = 'kiro-s1'
        driver._prompting = True
        assert driver.can_steer() is True
        assert await driver.steer('nudge', timeout=2) is True
        assert sent_methods == ['_session/steer']
        assert any(e.steer_ack == 'nudge' for e in events)
    finally:
        proc.kill()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.asyncio
async def test_h9a_claude_slash_command_defers_with_steer_note_without_spinning(
    workdir, tmp_path, monkeypatch
):
    """H9a: Claude Code inspects raw message content / strips STEER_NOTE so
    ``/compact`` defers to next turn and pauses steering without spin-looping
    ``take()``/``refuse()`` across subsequent event batches."""
    from cognitrix.providers.base import STEER_NOTE

    proj = tmp_path / 'proj'
    proj.mkdir()
    written_stdin: list[str] = []

    class _FakeClaudeSteer:
        def __init__(self):
            self.inbox = [SimpleNamespace(content='/compact')]
            self.take_count = 0
            self.refuse_count = 0

        def waiting(self) -> bool:
            return bool(self.inbox)

        def take(self):
            if not self.inbox:
                return None
            self.take_count += 1
            msgs = list(self.inbox)
            self.inbox.clear()
            return msgs, STEER_NOTE + '\n\n'.join(m.content for m in msgs)

        def refuse(self, msgs):
            self.refuse_count += 1
            self.inbox = list(msgs) + self.inbox

        async def confirm(self, _msgs):
            pass

    class _FakeClaudeProc:
        def __init__(self):
            self.detached = False
            self.stderr_lines: list[str] = []
            self.exited = threading.Event()
            self.stdin_lock = threading.Lock()
            self.stdin = SimpleNamespace(closed=False, close=lambda: None)

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/claude')
    monkeypatch.setattr(harness, '_stop', lambda proc: None)
    monkeypatch.setattr(harness, '_write_stdin', lambda proc, text: (written_stdin.append(text), True)[1])
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        lines = [
            json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'cl-1'}),
            json.dumps({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'part 1 '}}}),
            json.dumps({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'part 2 '}}}),
            json.dumps({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'part 3'}}}),
            json.dumps({'type': 'result', 'subtype': 'success', 'result': 'part 1 part 2 part 3', 'session_id': 'cl-1'}),
            None,
        ]
        for ln in lines:
            queue.put_nowait(ln)
        return _FakeClaudeProc()

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    fake_steer = _FakeClaudeSteer()
    llm = SimpleNamespace(provider='claude-code', model='', harness_mode='edit')
    tok = harness.turn.set(harness.TurnInfo(
        session_id='chat-h9a',
        folders=(Folder(str(proj), WRITE, 'proj', True),),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        steer=fake_steer,
    ))
    try:
        chunks = [r async for r in harness.stream(llm, [{'role': 'user', 'content': 'hello'}])]
    finally:
        harness.turn.reset(tok)

    assert 'part 1 part 2 part 3' in chunks[-1].llm_response
    assert fake_steer.take_count == 1, f'Expected single take() before pause, got {fake_steer.take_count}'
    assert fake_steer.refuse_count == 1
    assert len(fake_steer.inbox) == 1 and fake_steer.inbox[0].content == '/compact'
    assert written_stdin == []

    # Verify client_composed wiring guards raw leading-slash paths in stdin_message
    msg_json = json.loads(harness.stdin_message('claude-code', '/etc/hosts check it', client_composed=True))
    sent_text = msg_json['message']['content'][0]['text']
    assert not sent_text.lstrip().startswith('/')
    assert '/etc/hosts check it' in sent_text
    # Already-prefixed STEER_NOTE text is not double-prefixed
    already_prefixed = json.loads(
        harness.stdin_message('claude-code', STEER_NOTE + '/etc/hosts', client_composed=True)
    )['message']['content'][0]['text']
    assert already_prefixed.count(STEER_NOTE) == 1


@pytest.mark.asyncio
async def test_h10_acp_and_codex_filter_stale_notifications_by_session_thread_and_turn_id():
    """H10: Warm-pooled AcpTurn filters by sessionId and CodexTurn filters by
    threadId and turnId so delayed notifications from earlier turns never leak."""
    # 1) AcpTurn
    acp_events: list[Any] = []
    acp_turn = harness_rpc.AcpTurn(
        key='opencode', label='OpenCode', emit=acp_events.extend, approve=None, event_type=harness.Event,
    )
    acp_turn.peer = SimpleNamespace(closed=False)  # type: ignore[assignment]
    # Before session_id is assigned, all updates are ignored
    acp_turn.on_notification('session/update', {
        'sessionId': 'stale-s',
        'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'stale'}},
    })
    assert acp_events == []

    acp_turn.session_id = 'active-s'
    # Mismatched sessionId is ignored
    acp_turn.on_notification('session/update', {
        'sessionId': 'stale-s',
        'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'wrong'}},
    })
    assert acp_events == []
    # Matching sessionId is accepted
    acp_turn.on_notification('session/update', {
        'sessionId': 'active-s',
        'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'right'}},
    })
    assert [e.text for e in acp_events] == ['right']

    # 2) CodexTurn
    codex_events: list[Any] = []
    codex_turn = harness_rpc.CodexTurn(
        label='Codex', emit=codex_events.extend, approve=None, event_type=harness.Event,
    )
    codex_turn.peer = SimpleNamespace(closed=False)  # type: ignore[assignment]
    codex_turn._done = asyncio.get_running_loop().create_future()

    # Before thread_id is set, thread-scoped notifications are ignored
    codex_turn.on_notification('item/completed', {
        'threadId': 'old-thread',
        'item': {'id': 'm0', 'type': 'agentMessage', 'text': 'stale'},
    })
    codex_turn.on_notification('turn/completed', {
        'threadId': 'old-thread',
        'turn': {'id': 'old-turn', 'status': 'completed'},
    })
    assert codex_events == []
    assert not codex_turn._done.done()

    codex_turn.thread_id = 'new-thread'
    codex_turn.turn_id = 'new-turn'
    # Wrong threadId is ignored
    codex_turn.on_notification('item/completed', {
        'threadId': 'old-thread',
        'item': {'id': 'm1', 'type': 'agentMessage', 'text': 'wrong thread'},
    })
    # Right threadId, wrong turn.id on turn/completed is ignored
    codex_turn.on_notification('turn/completed', {
        'threadId': 'new-thread',
        'turn': {'id': 'old-turn', 'status': 'completed'},
    })
    assert codex_events == []
    assert not codex_turn._done.done()

    # Matching threadId + turn.id is accepted
    codex_turn.on_notification('item/completed', {
        'threadId': 'new-thread',
        'item': {'id': 'm2', 'type': 'agentMessage', 'text': 'good'},
    })
    codex_turn.on_notification('turn/completed', {
        'threadId': 'new-thread',
        'turn': {'id': 'new-turn', 'status': 'completed'},
    })
    assert any('good' in e.text for e in codex_events)
    assert codex_turn._done.done() and codex_turn._done.result() == 'completed'


@pytest.mark.asyncio
async def test_h11_bridge_start_failure_does_not_pool_toolless_process(workdir, tmp_path, monkeypatch):
    """H11: If ``Bridge.start()`` fails when ``need_bridge=True``, the tool-less
    subprocess must NOT be parked under ``mcp_enabled=True``."""
    proj = tmp_path / 'proj'
    proj.mkdir()

    async def boom_start(self):
        raise OSError('port bind failed')

    monkeypatch.setattr(Bridge, 'start', boom_start)
    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/opencode')
    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        def handle(msg, send):
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': 1, 'agentCapabilities': {}}})
            elif method == 'session/new':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's-nobridge'}})
            elif method == 'session/prompt':
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': 's-nobridge',
                    'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ok'}},
                }})
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

        return _FakeWarmRpcProc(loop, queue, handle)

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    async def allow_all(_name, _params):
        return True, ''

    async def call_tool(name, args):
        return 'ok', True

    tool_defs = ({'type': 'function', 'function': {'name': 'Lookup', 'description': 'x', 'parameters': {'type': 'object', 'properties': {}}}},)
    llm = SimpleNamespace(provider='opencode', model='', harness_mode='ask')
    tok = harness.turn.set(harness.TurnInfo(
        session_id='chat-h11',
        folders=(Folder(str(proj), WRITE, 'proj', True),),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        tools=tool_defs,
        call_tool=call_tool,
        approve=allow_all,
    ))
    try:
        chunks = [r async for r in harness.stream(llm, [{'role': 'user', 'content': 'hi'}])]
    finally:
        harness.turn.reset(tok)

    assert 'ok' in chunks[-1].llm_response
    assert harness_pool.pool.idle_count('/fake/opencode', key='opencode') == 0


@pytest.mark.asyncio
async def test_h3_pool_isolation_env_hash_codex_skip_and_compat_helpers(workdir, tmp_path, monkeypatch):
    """H3 + M10b: Verify caller_id, ambient child_env credential hashing,
    tools_hash, Codex anonymous-bridge pool skip, and signature-checking helpers."""
    proj = tmp_path / 'proj'
    proj.mkdir()

    # 1) Ambient credential keys in child_env() affect _pool_env_for_hash
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-first')
    env1 = harness._pool_env_for_hash({'CUSTOM': '1'})
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-second')
    env2 = harness._pool_env_for_hash({'CUSTOM': '1'})
    assert harness_pool.env_hash(env1) != harness_pool.env_hash(env2)

    # 2) _tools_hash is deterministic and sensitive to tool schemas and approval flag
    t_a = [{'name': 'Lookup', 'source_name': 'Lookup', 'description': 'd', 'input_schema': {'type': 'object'}}]
    t_b = [{'name': 'Search', 'source_name': 'Search', 'description': 'd', 'input_schema': {'type': 'object'}}]
    assert harness._tools_hash(t_a, has_approve=False) != harness._tools_hash(t_b, has_approve=False)
    assert harness._tools_hash(t_a, has_approve=False) != harness._tools_hash(t_a, has_approve=True)

    # 3) _rebind_bridge forwards rotate_token when supported and omits it when not
    seen_with_rot: dict[str, Any] = {}

    class _BridgeWithRotate:
        def rebind(self, tools=(), call_tool=None, approve=None, *, context=None, rotate_token=False):
            seen_with_rot['rotate_token'] = rotate_token

    harness._rebind_bridge(_BridgeWithRotate(), tools=[], rotate_token=True)
    assert seen_with_rot['rotate_token'] is True

    seen_without_rot: dict[str, Any] = {}

    class _BridgeWithoutRotate:
        def rebind(self, tools=(), call_tool=None, approve=None, *, context=None):
            seen_without_rot['called'] = True

    harness._rebind_bridge(_BridgeWithoutRotate(), tools=[], rotate_token=True)
    assert seen_without_rot['called'] is True

    # 4) Codex with need_bridge=True and no caller_id / no resume skips pooling
    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/codex')
    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    def fake_codex_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        def handle(msg, send):
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                send({'id': rid, 'result': {}})
            elif method == 'thread/start':
                send({'id': rid, 'result': {'thread': {'id': 'codex-anon-1'}}})
            elif method == 'turn/start':
                send({'id': rid, 'result': {'turn': {'id': 'turn-1'}}})
                send({'method': 'item/completed', 'params': {'threadId': 'codex-anon-1', 'item': {'id': 'm1', 'type': 'agentMessage', 'text': 'anon ok'}}})
                send({'method': 'turn/completed', 'params': {'threadId': 'codex-anon-1', 'turn': {'id': 'turn-1', 'status': 'completed'}}})

        return _FakeWarmRpcProc(loop, queue, handle)

    monkeypatch.setattr(harness, '_spawn', fake_codex_spawn)

    async def allow_all(_name, _params):
        return True, ''

    async def call_tool(name, args):
        return 'ok', True

    tool_defs = ({'type': 'function', 'function': {'name': 'Lookup', 'description': 'x', 'parameters': {'type': 'object', 'properties': {}}}},)
    llm = SimpleNamespace(provider='codex', model='', harness_mode='ask')
    tok = harness.turn.set(harness.TurnInfo(
        session_id=None,
        chat='',
        folders=(Folder(str(proj), WRITE, 'proj', True),),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        tools=tool_defs,
        call_tool=call_tool,
        approve=allow_all,
    ))
    try:
        chunks = [r async for r in harness.stream(llm, [{'role': 'user', 'content': 'hi'}])]
    finally:
        harness.turn.reset(tok)

    assert 'anon ok' in chunks[-1].llm_response
    assert harness_pool.pool.idle_count('/fake/codex', key='codex') == 0


@pytest.mark.asyncio
async def test_m10a_finally_cleanup_runs_even_if_driver_cancel_is_cancelled(workdir, tmp_path, monkeypatch):
    """M10a: Even if ``driver.cancel()`` raises ``CancelledError`` during
    teardown, ``peer.unbind_handlers()`` and ``pool.release()`` still run and
    cancellation is preserved afterwards."""
    proj = tmp_path / 'proj'
    proj.mkdir()
    unbind_called = False
    release_called = False

    orig_unbind = harness_rpc.Peer.unbind_handlers
    orig_release = harness_pool.pool.release

    def spy_unbind(self):
        nonlocal unbind_called
        unbind_called = True
        return orig_unbind(self)

    def spy_release(entry, *, session_id='', reusable=True):
        nonlocal release_called
        release_called = True
        assert reusable is False
        return orig_release(entry, session_id=session_id, reusable=reusable)

    monkeypatch.setattr(harness_rpc.Peer, 'unbind_handlers', spy_unbind)
    monkeypatch.setattr(harness_pool.pool, 'release', spy_release)
    monkeypatch.setattr(harness, 'find_program', lambda k: '/fake/opencode')
    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    orig_driver_for = harness_rpc.driver_for

    def cancelling_driver_for(*args, **kwargs):
        d = orig_driver_for(*args, **kwargs)

        async def cancel_raises():
            raise asyncio.CancelledError('double cancel')

        d.cancel = cancel_raises  # type: ignore[method-assign]
        return d

    monkeypatch.setattr(harness_rpc, 'driver_for', cancelling_driver_for)

    def fake_spawn(argv, stdin_text, cwd, env_extra, loop, queue, keep_open=False):
        def handle(msg, send):
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': 1, 'agentCapabilities': {}}})
            elif method == 'session/new':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's-m10a'}})
            elif method == 'session/prompt':
                send({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32000, 'message': 'turn failed'}})

        return _FakeWarmRpcProc(loop, queue, handle)

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    async def allow_all(_name, _params):
        return True, ''

    llm = SimpleNamespace(provider='opencode', model='', harness_mode='ask')
    tok = harness.turn.set(harness.TurnInfo(
        session_id='chat-m10a',
        folders=(Folder(str(proj), WRITE, 'proj', True),),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        approve=allow_all,
    ))
    try:
        with pytest.raises(asyncio.CancelledError):
            async for _ in harness.stream(llm, [{'role': 'user', 'content': 'hi'}]):
                pass
    finally:
        harness.turn.reset(tok)

    assert unbind_called is True
    assert release_called is True
    assert harness_pool.pool.idle_count('/fake/opencode', key='opencode') == 0


@pytest.mark.asyncio
async def test_m10c_peer_write_error_closes_peer_and_invokes_on_close_once():
    """M10c + M6: ``Peer._fail_waiting()`` sets ``closed=True`` and calls
    ``on_close()`` once; ``Peer.close()`` is idempotent; oversized frames are
    dropped without breaking subsequent frames."""
    close_calls = 0

    def on_close():
        nonlocal close_calls
        close_calls += 1

    class _BrokenStdin:
        def write(self, _data):
            raise BrokenPipeError('broken pipe')

        def flush(self):
            pass

    q: asyncio.Queue = asyncio.Queue()
    peer = harness_rpc.Peer(SimpleNamespace(stdin=_BrokenStdin()), q, on_close=on_close)
    reader = asyncio.get_running_loop().create_task(peer.run())
    with pytest.raises(harness_rpc.Closed):
        await peer.request('initialize', {}, timeout=2)
    assert peer.closed is True
    assert peer._write_error
    assert close_calls == 1

    # Ending Peer.run() and calling Peer.close() again must NOT fire on_close a second time.
    q.put_nowait(None)
    await reader
    peer.close()
    assert close_calls == 1

    # M6: Oversized line (> MAX_MCP_MESSAGE_BYTES) is dropped, next valid line still dispatches.
    got_notifs: list[tuple[str, Any]] = []
    q2: asyncio.Queue = asyncio.Queue()
    peer2 = harness_rpc.Peer(
        SimpleNamespace(stdin=io.BytesIO()),
        q2,
        jsonrpc=True,
        on_notification=lambda m, p: got_notifs.append((m, p)),
    )
    q2.put_nowait('{"jsonrpc":"2.0","method":"huge","params":{"blob":"' + ('x' * (acp_protocol.MAX_MCP_MESSAGE_BYTES + 64)) + '"}}')
    q2.put_nowait('{"jsonrpc":"2.0","method":"ok","params":{"n":1}}')
    q2.put_nowait(None)
    await peer2.run()
    assert got_notifs == [('ok', {'n': 1})]


@pytest.mark.asyncio
async def test_m11_v2_async_prompting_flag_and_terminal_card_statuses_and_h2_close_all():
    """M11a/b + H2: Fast ACP v2 ACK keeps ``_prompting=True`` during
    ``wait_idle()``, ``_card()`` stores ``status`` and pops all terminal
    statuses (including ``cancelled``/``done``/``error``), and sync
    ``mcp_bridge.close_all()`` is called cleanly without TypeError."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    events: list[Any] = []
    prompt_accepted = asyncio.Event()
    finish_turn = asyncio.Event()
    was_prompting_during_wait: list[bool] = []
    close_all_calls = 0

    class _SyncBridge:
        def close_all(self):
            nonlocal close_all_calls
            close_all_calls += 1

    def handle(msg, send):
        method = msg.get('method')
        rid = msg.get('id')
        if method == 'initialize':
            send({'jsonrpc': '2.0', 'id': rid, 'result': {
                'protocolVersion': 2,
                'info': {'name': 'v2-m11', 'version': '2.0.0'},
                'capabilities': {'session': {'steer': True}},
            }})
        elif method == 'session/new':
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's-m11'}})
        elif method == 'session/prompt':
            # Immediate async ACK
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'accepted': True, 'turnId': 't-m11'}})
            loop.call_soon_threadsafe(prompt_accepted.set)

            async def _finish():
                await finish_turn.wait()
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': 's-m11',
                    'update': {'sessionUpdate': 'state_update', 'state': 'idle', 'stopReason': 'end_turn'},
                }})

            loop.call_soon_threadsafe(lambda: loop.create_task(_finish()))

    proc = _FakeWarmRpcProc(loop, q, handle)
    driver = harness_rpc.AcpTurn(
        key='opencode',
        label='OpenCode',
        emit=events.extend,
        approve=None,
        event_type=harness.Event,
        mcp_bridge=_SyncBridge(),  # type: ignore[arg-type]
    )
    peer = harness_rpc.Peer(proc, q, on_request=driver.on_request, on_notification=driver.on_notification)
    reader = loop.create_task(peer.run())
    run_task = loop.create_task(driver.run(
        peer, cwd='/tmp', extra_dirs=[], model='', resume=None,
        text='hi', full_text='hi', mcp_servers=[],
    ))
    try:
        await asyncio.wait_for(prompt_accepted.wait(), timeout=2)
        for _ in range(50):
            if driver._waiting_idle:
                break
            await asyncio.sleep(0.01)
        assert driver._waiting_idle is True
        was_prompting_during_wait.append(driver._prompting)
        assert driver._prompting is True
        assert driver.can_steer() is True

        # M11b: check _card() stores status and pops all terminal statuses
        driver._card({'sessionUpdate': 'tool_call', 'toolCallId': 't-cancel', 'kind': 'subagent', 'title': 'Sub-agent', 'status': 'in_progress'})
        assert driver._calls['t-cancel']['status'] == 'in_progress'
        card_done = driver._card({'sessionUpdate': 'tool_call_update', 'toolCallId': 't-cancel', 'status': 'cancelled'})
        assert card_done is not None and card_done['status'] == 'error'
        assert 't-cancel' not in driver._calls

        for term_status, expected_card_status in (('canceled', 'error'), ('error', 'error'), ('done', 'done')):
            cid = f't-{term_status}'
            driver._card({'sessionUpdate': 'tool_call', 'toolCallId': cid, 'kind': 'other', 'title': 'Work', 'status': 'pending'})
            out = driver._card({'sessionUpdate': 'tool_call_update', 'toolCallId': cid, 'status': term_status})
            assert out is not None and out['status'] == expected_card_status
            assert cid not in driver._calls

        finish_turn.set()
        await asyncio.wait_for(run_task, timeout=2)
    finally:
        if not run_task.done():
            run_task.cancel()
            await asyncio.gather(run_task, return_exceptions=True)
        proc.kill()
        await asyncio.gather(reader, return_exceptions=True)

    assert was_prompting_during_wait == [True]
    assert close_all_calls == 1


# ── 8. Custom ACP Authentication Handshake & Pool Isolation (Codex P2) ──────


@pytest.mark.asyncio
async def test_custom_acp_v1_and_v2_auth_handshake_and_empty_auth_skip(workdir):
    """Custom ACP harnesses authenticate before session/new or session/resume:
    - ACP v1 sends ``initialize`` -> ``authenticate`` (``{methodId}``) -> ``session/new`` -> ``session/prompt``.
    - ACP v2 sends ``initialize`` -> ``auth/login`` (``{methodId}``) -> ``session/new`` (or ``session/resume``) -> ``session/prompt``.
    - Empty ``auth_method`` skips authentication completely."""
    acp_registry.save_custom_harness({
        'id': 'auth-v1-agent',
        'label': 'Auth V1 Agent',
        'command': 'auth-v1-bin',
        'args': ['acp'],
        'auth_method': 'api_key',
    })
    acp_registry.save_custom_harness({
        'id': 'auth-v2-agent',
        'label': 'Auth V2 Agent',
        'command': 'auth-v2-bin',
        'args': ['acp'],
        'auth_method': 'oauth_device',
    })
    acp_registry.save_custom_harness({
        'id': 'no-auth-agent',
        'label': 'No Auth Agent',
        'command': 'no-auth-bin',
        'args': ['acp'],
        'auth_method': '',
    })

    async def _run_case(
        *,
        key: str,
        v2: bool,
        resume: str | None = None,
        explicit_auth: str | None = None,
    ) -> tuple[list[tuple[str, Any]], harness_rpc.AcpTurn]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        events: list[Any] = []
        seen: list[tuple[str, Any]] = []

        def handle(msg, send):
            method = msg.get('method')
            rid = msg.get('id')
            if method:
                seen.append((method, msg.get('params')))
            if method == 'initialize':
                if v2:
                    send({'jsonrpc': '2.0', 'id': rid, 'result': {
                        'protocolVersion': 2,
                        'info': {'name': key, 'version': '2.0.0'},
                        'capabilities': {'session': {'resume': True}},
                    }})
                else:
                    send({'jsonrpc': '2.0', 'id': rid, 'result': {
                        'protocolVersion': 1,
                        'agentInfo': {'name': key, 'version': '1.0.0'},
                        'agentCapabilities': {},
                    }})
            elif method in ('authenticate', 'auth/login'):
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'authenticated': True}})
            elif method == 'session/new':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'sess-new'}})
            elif method == 'session/resume':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': msg['params']['sessionId']}})
            elif method == 'session/prompt':
                sid = msg['params']['sessionId']
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': sid,
                    'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ok'}},
                }})
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

        proc = _FakeWarmRpcProc(loop, q, handle)
        driver = harness_rpc.AcpTurn(
            key=key,
            label=key,
            emit=events.extend,
            approve=None,
            event_type=harness.Event,
            auth_method=explicit_auth,
        )
        peer = harness_rpc.Peer(proc, q, on_request=driver.on_request, on_notification=driver.on_notification)
        reader = loop.create_task(peer.run())
        try:
            await driver.run(
                peer, cwd='/tmp', extra_dirs=[], model='', resume=resume,
                text='hello', full_text='hello', mcp_servers=[],
            )
        finally:
            proc.kill()
            await asyncio.gather(reader, return_exceptions=True)
        assert any(e.text == 'ok' for e in events)
        return seen, driver

    # 1. ACP v1 with saved auth_method (resolved automatically when auth_method=None)
    v1_seen, v1_driver = await _run_case(key='acp:auth-v1-agent', v2=False)
    assert [m for m, _ in v1_seen] == ['initialize', 'authenticate', 'session/new', 'session/prompt']
    assert v1_seen[1] == ('authenticate', {'methodId': 'api_key'})
    assert v1_driver.capabilities is not None and v1_driver.acp_generation == acp_protocol.ACP_V1

    # 2. ACP v2 with saved auth_method -> new session
    v2_new_seen, v2_new_driver = await _run_case(key='acp:auth-v2-agent', v2=True)
    assert [m for m, _ in v2_new_seen] == ['initialize', 'auth/login', 'session/new', 'session/prompt']
    assert v2_new_seen[1] == ('auth/login', {'methodId': 'oauth_device'})
    assert v2_new_driver.capabilities is not None and v2_new_driver.acp_generation == acp_protocol.ACP_V2

    # 3. ACP v2 with saved auth_method -> resumed session
    v2_res_seen, _ = await _run_case(key='acp:auth-v2-agent', v2=True, resume='prev-sess-42')
    assert [m for m, _ in v2_res_seen] == ['initialize', 'auth/login', 'session/resume', 'session/prompt']
    assert v2_res_seen[1] == ('auth/login', {'methodId': 'oauth_device'})
    assert v2_res_seen[2][1]['sessionId'] == 'prev-sess-42'

    # 4. Custom harness with empty auth_method skips auth completely
    no_auth_seen, _ = await _run_case(key='acp:no-auth-agent', v2=False)
    assert [m for m, _ in no_auth_seen] == ['initialize', 'session/new', 'session/prompt']

    # 5. Explicitly passing auth_method='' overrides saved registry auth_method
    override_seen, _ = await _run_case(key='acp:auth-v1-agent', v2=False, explicit_auth='')
    assert [m for m, _ in override_seen] == ['initialize', 'session/new', 'session/prompt']


@pytest.mark.parametrize('v2,expected_method', [(False, 'authenticate'), (True, 'auth/login')])
@pytest.mark.asyncio
async def test_custom_acp_failed_auth_raises_rpc_error_and_leaves_caps_unset(v2: bool, expected_method: str):
    """If ACP authentication fails, AcpTurn raises RpcError, never sends
    session/new, and leaves capabilities / _caps unset so the process is not
    treated as initialized or reusable."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    seen_methods: list[str] = []

    def handle(msg, send):
        method = msg.get('method')
        rid = msg.get('id')
        if method:
            seen_methods.append(method)
        if method == 'initialize':
            if v2:
                send({'jsonrpc': '2.0', 'id': rid, 'result': {
                    'protocolVersion': 2,
                    'info': {'name': 'fail-v2', 'version': '2.0.0'},
                    'capabilities': {},
                }})
            else:
                send({'jsonrpc': '2.0', 'id': rid, 'result': {
                    'protocolVersion': 1,
                    'agentCapabilities': {},
                }})
        elif method in ('authenticate', 'auth/login'):
            send({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32001, 'message': 'Authentication required'}})

    proc = _FakeWarmRpcProc(loop, q, handle)
    driver = harness_rpc.AcpTurn(
        key='acp:failing-auth',
        label='Failing Auth',
        emit=lambda _e: None,
        approve=None,
        event_type=harness.Event,
        auth_method='bad-token',
    )
    peer = harness_rpc.Peer(proc, q, on_request=driver.on_request, on_notification=driver.on_notification)
    reader = loop.create_task(peer.run())
    try:
        with pytest.raises(harness_rpc.RpcError, match='Authentication required'):
            await driver.run(
                peer, cwd='/tmp', extra_dirs=[], model='', resume=None,
                text='hi', full_text='hi', mcp_servers=[],
            )
    finally:
        proc.kill()
        await asyncio.gather(reader, return_exceptions=True)

    assert seen_methods == ['initialize', expected_method]
    assert 'session/new' not in seen_methods
    assert driver.capabilities is None
    assert driver._caps is None
    assert driver._raw_init_result is None


@pytest.mark.asyncio
async def test_custom_acp_warm_reuse_skips_auth_and_auth_method_change_prevents_reuse(
    workdir, tmp_path, monkeypatch,
):
    """Warm-reused AcpTurn skips duplicate initialize and authenticate/auth/login,
    while changing a custom harness's auth_method produces a distinct PoolKey,
    evicts idle pooled entries, and spawns a fresh process with the new auth."""
    # Part 1: Direct AcpTurn with initialized_caps skips initialize and auth/login
    loop = asyncio.get_running_loop()
    q_warm: asyncio.Queue = asyncio.Queue()
    warm_methods: list[str] = []

    def handle_warm(msg, send):
        method = msg.get('method')
        rid = msg.get('id')
        if method:
            warm_methods.append(method)
        if method == 'session/resume':
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': msg['params']['sessionId']}})
        elif method == 'session/prompt':
            send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                'sessionId': msg['params']['sessionId'],
                'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'warm ok'}},
            }})
            send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

    proc_warm = _FakeWarmRpcProc(loop, q_warm, handle_warm)
    warm_driver = harness_rpc.AcpTurn(
        key='acp:warm-auth',
        label='Warm Auth',
        emit=lambda _e: None,
        approve=None,
        event_type=harness.Event,
        initialized_caps=acp_protocol.AcpCapabilities(generation=acp_protocol.ACP_V2, can_resume=True),
        auth_method='oauth_device',
    )
    peer_warm = harness_rpc.Peer(
        proc_warm, q_warm, on_request=warm_driver.on_request, on_notification=warm_driver.on_notification,
    )
    reader_warm = loop.create_task(peer_warm.run())
    try:
        await warm_driver.run(
            peer_warm, cwd='/tmp', extra_dirs=[], model='', resume='warm-s1',
            text='follow up', full_text='follow up', mcp_servers=[],
        )
    finally:
        proc_warm.kill()
        await asyncio.gather(reader_warm, return_exceptions=True)

    assert warm_methods == ['session/resume', 'session/prompt']

    # Part 2: End-to-end through harness.stream() warm pool + auth_method change
    proj = tmp_path / 'proj'
    proj.mkdir()
    fake_bin = tmp_path / 'custom-auth-cli'
    fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_bin.chmod(0o755)

    acp_registry.save_custom_harness({
        'id': 'pooled-auth',
        'label': 'Pooled Auth',
        'command': str(fake_bin),
        'args': ['acp'],
        'auth_method': 'method-a',
    })

    spawns: list[_FakeWarmRpcProc] = []
    init_calls = 0
    auth_calls: list[tuple[str, Any]] = []

    monkeypatch.setattr(harness, '_stop', lambda proc: proc.kill())
    monkeypatch.setattr(harness_pool.pool, '_stop_fn', lambda proc: proc.kill())

    def fake_spawn(argv, stdin_text, cwd, env_extra, spawn_loop, spawn_queue, keep_open=False):
        def handle(msg, send):
            nonlocal init_calls
            method = msg.get('method')
            rid = msg.get('id')
            if method == 'initialize':
                init_calls += 1
                send({'jsonrpc': '2.0', 'id': rid, 'result': {
                    'protocolVersion': 1,
                    'agentCapabilities': {'sessionCapabilities': {'resume': {}}},
                }})
            elif method in ('authenticate', 'auth/login'):
                auth_calls.append((method, msg.get('params')))
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'authenticated': True}})
            elif method == 'session/new':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 'p-sess-1'}})
            elif method == 'session/resume':
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': msg['params']['sessionId']}})
            elif method == 'session/prompt':
                send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                    'sessionId': msg['params']['sessionId'],
                    'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'done'}},
                }})
                send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})

        p = _FakeWarmRpcProc(spawn_loop, spawn_queue, handle)
        spawns.append(p)
        return p

    monkeypatch.setattr(harness, '_spawn', fake_spawn)

    async def allow_all(_name, _params):
        return True, ''

    llm = SimpleNamespace(provider='acp:pooled-auth', model='', harness_mode='ask')
    folder = (Folder(str(proj), WRITE, 'proj', True),)

    async def _run_turn(msgs: list[dict[str, Any]]) -> str:
        tok = harness.turn.set(harness.TurnInfo(
            session_id='chat-pooled-auth',
            folders=folder,
            host_process_mode=HostProcessMode.TRUSTED_LOCAL,
            approve=allow_all,
        ))
        try:
            chunks = [r async for r in harness.stream(llm, msgs)]
            return chunks[-1].llm_response
        finally:
            harness.turn.reset(tok)

    # Turn 1: cold start with method-a
    assert 'done' in await _run_turn([{'role': 'user', 'content': 'one'}])
    assert len(spawns) == 1
    assert init_calls == 1
    assert auth_calls == [('authenticate', {'methodId': 'method-a'})]
    assert harness_pool.pool.idle_count(str(fake_bin), key='acp:pooled-auth') == 1
    entry_a = next(iter(harness_pool.pool._entries.values()))
    pool_key_a = entry_a.pool_key

    # Turn 2: warm hit with same auth_method='method-a' -> reuses proc, skips init & auth
    assert 'done' in await _run_turn([
        {'role': 'user', 'content': 'one'},
        {'role': 'assistant', 'content': 'done'},
        {'role': 'user', 'content': 'two'},
    ])
    assert len(spawns) == 1
    assert init_calls == 1
    assert auth_calls == [('authenticate', {'methodId': 'method-a'})]

    # Changing auth_method via save_custom_harness evicts the idle process immediately
    acp_registry.save_custom_harness({
        'id': 'pooled-auth',
        'label': 'Pooled Auth',
        'command': str(fake_bin),
        'args': ['acp'],
        'auth_method': 'method-b',
    })
    assert harness_pool.pool.idle_count(str(fake_bin), key='acp:pooled-auth') == 0
    assert spawns[0].poll() is not None

    # Turn 3: spawns a fresh process with distinct PoolKey and authenticates with method-b
    assert 'done' in await _run_turn([
        {'role': 'user', 'content': 'one'},
        {'role': 'assistant', 'content': 'done'},
        {'role': 'user', 'content': 'two'},
        {'role': 'assistant', 'content': 'done'},
        {'role': 'user', 'content': 'three'},
    ])
    assert len(spawns) == 2
    assert init_calls == 2
    assert auth_calls == [
        ('authenticate', {'methodId': 'method-a'}),
        ('authenticate', {'methodId': 'method-b'}),
    ]
    entry_b = next(iter(harness_pool.pool._entries.values()))
    assert entry_b.pool_key != pool_key_a
    assert entry_b.pool_key.env_hash != pool_key_a.env_hash

    # Even if auth_method changes without going through save_custom_harness eviction,
    # PoolKey.env_hash differs so the parked method-b process is NOT reused.
    orig_get = acp_registry.get_custom_harness
    monkeypatch.setattr(
        acp_registry,
        'get_custom_harness',
        lambda p: acp_registry.CustomAcpHarness(
            id='pooled-auth',
            label='Pooled Auth',
            command=str(fake_bin),
            args=('acp',),
            auth_method='method-c',
        ) if p == 'acp:pooled-auth' else orig_get(p),
    )
    assert 'done' in await _run_turn([
        {'role': 'user', 'content': 'one'},
        {'role': 'assistant', 'content': 'done'},
        {'role': 'user', 'content': 'two'},
        {'role': 'assistant', 'content': 'done'},
        {'role': 'user', 'content': 'three'},
        {'role': 'assistant', 'content': 'done'},
        {'role': 'user', 'content': 'four'},
    ])
    assert len(spawns) == 3
    assert auth_calls[-1] == ('authenticate', {'methodId': 'method-c'})
    monkeypatch.setattr(acp_registry, 'get_custom_harness', orig_get)

    # Deleting the custom harness also evicts its idle pooled processes
    assert harness_pool.pool.idle_count(str(fake_bin), key='acp:pooled-auth') >= 1
    assert acp_registry.delete_custom_harness('pooled-auth') is True
    assert harness_pool.pool.idle_count(str(fake_bin), key='acp:pooled-auth') == 0
