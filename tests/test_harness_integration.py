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
    monkeypatch.setattr(cli_models, '_acp', lambda a, env_extra=None: [('goose-1', 'Goose 1')])
    listed = cli_models.fetch('acp:goose-local')
    assert list(listed.models) == ['goose-1']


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
