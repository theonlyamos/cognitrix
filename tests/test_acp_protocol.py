"""Tests for dual-generation ACP v1/v2 protocol layer and MCP-over-ACP bridge."""
from __future__ import annotations

import asyncio
import contextvars
import json
import pytest

from cognitrix.providers import acp_protocol as acp
from cognitrix.providers.harness_bridge import Bridge


# ── 1. Protocol Version & Generation Detection ──────────────────────────────


def test_build_initialize_params_v2_negotiating_defaults():
    params = acp.build_initialize_params()
    assert params['protocolVersion'] == acp.ACP_V2 == 2
    assert params['clientInfo'] == {'name': 'cognitrix', 'title': 'Cognitrix', 'version': '1'}
    assert params['info'] == {'name': 'cognitrix', 'title': 'Cognitrix', 'version': '1'}

    v1_caps = params['clientCapabilities']
    assert v1_caps['fs'] == {'readTextFile': False, 'writeTextFile': False}
    assert v1_caps['terminal'] is False
    assert v1_caps['mcpOverAcp'] is True
    assert v1_caps['elicitation'] == {'form': {}}

    v2_caps = params['capabilities']
    assert v2_caps['fs'] == {'readTextFile': False, 'writeTextFile': False}
    assert v2_caps['terminal'] is False
    assert v2_caps['mcpOverAcp'] is True
    assert v2_caps['mcp'] == {'acp': True}
    assert v2_caps['elicitation'] == {'form': {}}


def test_build_initialize_params_feature_flags_and_v1():
    params = acp.build_initialize_params(
        client_name='custom',
        client_title='Custom',
        client_version='2.3',
        supports_mcp_over_acp=False,
        supports_elicitation=False,
    )
    assert params['clientInfo'] == {'name': 'custom', 'title': 'Custom', 'version': '2.3'}
    assert 'mcpOverAcp' not in params['clientCapabilities']
    assert 'elicitation' not in params['clientCapabilities']
    assert 'mcpOverAcp' not in params['capabilities']
    assert 'mcp' not in params['capabilities']
    assert 'elicitation' not in params['capabilities']

    v1_only = acp.build_initialize_params(protocol_version=acp.ACP_V1)
    assert v1_only['protocolVersion'] == 1
    assert 'info' not in v1_only
    assert 'capabilities' not in v1_only
    assert v1_only['clientCapabilities'] == {
        'fs': {'readTextFile': False, 'writeTextFile': False},
        'terminal': False,
    }


def test_detect_acp_generation_uses_response_shape_not_protocol_version():
    # Genuine ACP v2 response includes top-level "info" dict.
    assert acp.detect_acp_generation({'protocolVersion': 2, 'info': {'name': 'kiro', 'version': '3.0'}}) == acp.ACP_V2
    assert acp.detect_acp_generation({'info': {}}) == acp.ACP_V2

    # Agents like agy may report protocolVersion: 2 with v1 agentInfo/agentCapabilities payloads.
    agy_like = {
        'protocolVersion': 2,
        'agentInfo': {'name': 'antigravity', 'version': '1.5.0'},
        'agentCapabilities': {'loadSession': True},
    }
    assert acp.detect_acp_generation(agy_like) == acp.ACP_V1

    assert acp.detect_acp_generation({'protocolVersion': 1, 'agentCapabilities': {}}) == acp.ACP_V1
    assert acp.detect_acp_generation({'info': None}) == acp.ACP_V1
    assert acp.detect_acp_generation({}) == acp.ACP_V1
    assert acp.detect_acp_generation(None) == acp.ACP_V1


def test_extract_capabilities_v1_and_v2():
    v1_init = {
        'protocolVersion': 1,
        'agentInfo': {'name': 'copilot', 'version': '0.9.1'},
        'agentCapabilities': {
            'loadSession': True,
            'sessionCapabilities': {'resume': {}, 'additionalDirectories': {}},
            'mcpCapabilities': {'http': True},
            'promptCapabilities': {'image': True},
        },
        'authMethods': [{'id': 'github', 'name': 'GitHub'}],
    }
    caps_v1 = acp.extract_capabilities(v1_init, acp.detect_acp_generation(v1_init))
    assert caps_v1 == acp.AcpCapabilities(
        generation=acp.ACP_V1,
        mcp_http=True,
        mcp_over_acp=False,
        prompt_image=True,
        can_resume=True,
        can_load=True,
        additional_dirs=True,
        supports_async_prompt=False,
        auth_methods=[{'id': 'github', 'name': 'GitHub'}],
        agent_name='copilot',
        agent_version='0.9.1',
    )

    v2_init = {
        'protocolVersion': 2,
        'info': {'name': 'fx', 'version': '2.1.0'},
        'capabilities': {
            'mcp': {'http': {}, 'acp': {}},
            'session': {'resume': True, 'additionalDirectories': True},
            'prompt': {'image': True},
            'auth': {'methods': [{'id': 'env_var', 'name': 'API Key'}, 'oauth']},
        },
    }
    caps_v2 = acp.extract_capabilities(v2_init, acp.detect_acp_generation(v2_init))
    assert caps_v2 == acp.AcpCapabilities(
        generation=acp.ACP_V2,
        mcp_http=True,
        mcp_over_acp=True,
        prompt_image=True,
        can_resume=True,
        can_load=False,
        additional_dirs=True,
        supports_async_prompt=True,
        auth_methods=[{'id': 'env_var', 'name': 'API Key'}, {'id': 'oauth'}],
        agent_name='fx',
        agent_version='2.1.0',
    )


def test_extract_capabilities_disabled_objects_and_defaults():
    empty = acp.extract_capabilities(None)
    assert empty.generation == acp.ACP_V1
    assert not empty.mcp_http
    assert not empty.mcp_over_acp
    assert not empty.can_resume
    assert not empty.can_load
    assert empty.auth_methods == []

    disabled_v2 = {
        'info': {'name': 'strict-agent', 'version': '2.0'},
        'capabilities': {
            'mcp': {'http': {'enabled': False}, 'acp': {'supported': False}},
            'prompt': {'async': {'enabled': False}, 'image': False},
        },
    }
    caps = acp.extract_capabilities(disabled_v2)
    assert caps.generation == acp.ACP_V2
    assert not caps.mcp_http
    assert not caps.mcp_over_acp
    assert not caps.supports_async_prompt


# ── 2. Method & Payload Translation Helpers ─────────────────────────────────


def test_resume_method_and_auth_translation():
    assert acp.resume_method(acp.AcpCapabilities(can_resume=True, can_load=True)) == ('session/resume', False)
    assert acp.resume_method(acp.AcpCapabilities(can_resume=False, can_load=True)) == ('session/load', True)
    assert acp.resume_method(acp.AcpCapabilities(can_resume=False, can_load=False)) == (None, False)

    extra = {'token': 'abc', 'methodId': 'ignored'}
    m1, p1 = acp.auth_request(acp.AcpCapabilities(generation=acp.ACP_V1), 'oauth', extra)
    assert m1 == 'authenticate'
    assert p1 == {'methodId': 'oauth', 'token': 'abc'}
    assert extra['methodId'] == 'ignored'  # caller dict not mutated
    assert acp.logout_method(acp.AcpCapabilities(generation=acp.ACP_V1)) == 'logout'

    m2, p2 = acp.auth_request(acp.AcpCapabilities(generation=acp.ACP_V2), 'agent_oauth', {'scope': 'full'})
    assert m2 == 'auth/login'
    assert p2 == {'methodId': 'agent_oauth', 'scope': 'full'}
    assert acp.logout_method(acp.AcpCapabilities(generation=acp.ACP_V2)) == 'auth/logout'


def test_normalize_session_models_config_options_and_legacy():
    opened_flat = {
        'configOptions': [
            {'id': 'mode', 'category': 'mode', 'options': [{'value': 'code', 'name': 'Code'}]},
            {
                'id': 'model_selector',
                'category': 'model',
                'currentValue': 'claude-4',
                'options': [
                    {'value': 'claude-4', 'name': 'Claude 4', 'description': 'Balanced'},
                    {'value': 'gpt-5', 'name': 'GPT-5'},
                    {'value': 'claude-4', 'name': 'Duplicate'},
                ],
            },
        ],
    }
    models, current = acp.normalize_session_models(opened_flat)
    assert current == 'claude-4'
    assert models == [
        {'id': 'claude-4', 'name': 'Claude 4', 'description': 'Balanced'},
        {'id': 'gpt-5', 'name': 'GPT-5'},
    ]

    opened_grouped = {
        'configOptions': [
            {
                'id': 'model',
                'currentValue': 'gemini-3',
                'options': [
                    {
                        'group': 'google',
                        'name': 'Google',
                        'options': [{'value': 'gemini-3', 'name': 'Gemini 3'}],
                    },
                ],
            },
        ],
    }
    g_models, g_cur = acp.normalize_session_models(opened_grouped)
    assert g_cur == 'gemini-3'
    assert g_models == [{'id': 'gemini-3', 'name': 'Gemini 3', 'group': 'Google'}]

    opened_legacy = {
        'models': {
            'currentModelId': 'sonnet',
            'availableModels': [
                {'modelId': 'sonnet', 'name': 'Claude Sonnet'},
                {'modelId': 'opus', 'displayName': 'Claude Opus', 'description': 'Deep'},
            ],
        },
    }
    l_models, l_cur = acp.normalize_session_models(opened_legacy)
    assert l_cur == 'sonnet'
    assert l_models == [
        {'id': 'sonnet', 'name': 'Claude Sonnet'},
        {'id': 'opus', 'name': 'Claude Opus', 'description': 'Deep'},
    ]

    assert acp.normalize_session_models(None) == ([], None)


def test_model_select_and_mcp_server_selection_and_permission_normalization():
    v1_caps = acp.AcpCapabilities(generation=acp.ACP_V1, mcp_http=True, mcp_over_acp=False)
    v2_caps = acp.AcpCapabilities(generation=acp.ACP_V2, mcp_http=False, mcp_over_acp=True)

    assert acp.model_select_request(
        v2_caps,
        {'configOptions': [{'id': 'primary_model', 'category': 'model'}]},
        'S1',
        'gpt-5',
    ) == ('session/set_config_option', {'sessionId': 'S1', 'configId': 'primary_model', 'value': 'gpt-5'})
    assert acp.model_select_request(v1_caps, {'models': {}}, 'S1', 'sonnet') == (
        'session/set_model',
        {'sessionId': 'S1', 'modelId': 'sonnet'},
    )
    assert acp.model_select_request(v2_caps, {'models': {}}, 'S1', 'sonnet') is None

    servers = [
        {'type': 'http', 'name': 'cognitrix', 'url': 'http://127.0.0.1:9999/mcp/tok'},
        {'type': 'http', 'name': 'other', 'url': 'http://127.0.0.1:8888/mcp'},
    ]
    kept, dropped = acp.select_mcp_servers(servers, v2_caps, enable_mcp_over_acp=True)
    assert kept == [{'type': 'acp', 'id': 'cognitrix', 'name': 'cognitrix'}]
    assert dropped == [servers[1]]

    v2_perm = {'sessionId': 'S1', 'subject': {'toolCallId': 'c1', 'kind': 'execute', 'title': 'ls'}}
    norm = acp.normalize_permission_params(v2_perm)
    assert norm['toolCall'] == v2_perm['subject']


# ── 3. AcpTurnStateTracker (v1 sync + v2 async) ─────────────────────────────


def test_turn_state_tracker_v1_synchronous():
    async def scenario():
        tracker = acp.AcpTurnStateTracker(generation=acp.ACP_V1)
        tracker.begin_prompt()
        res = await tracker.finish_prompt({'stopReason': 'end_turn', 'usage': {'inputTokens': 5}})
        assert res == {'stopReason': 'end_turn', 'usage': {'inputTokens': 5}}
        assert tracker.is_idle

        # v1 empty reply still completes synchronously with default stopReason.
        tracker.begin_prompt()
        res2 = await tracker.finish_prompt({})
        assert res2 == {'stopReason': 'end_turn'}

    asyncio.run(scenario())


def test_turn_state_tracker_v2_async_state_update_idle():
    async def scenario():
        tracker = acp.AcpTurnStateTracker(generation=acp.ACP_V2)
        tracker.begin_prompt()

        done_immediately = tracker.handle_prompt_result({'accepted': True, 'turnId': 'turn-42'})
        assert done_immediately is False
        assert not tracker.is_idle
        assert tracker.turn_id == 'turn-42'

        # Non-terminal updates keep tracker pending.
        assert tracker.feed_update({'sessionUpdate': 'state_update', 'state': 'running'}) is False
        assert tracker.feed_update({
            'sessionUpdate': 'agent_message_chunk',
            'content': {'type': 'text', 'text': 'working...'},
        }) is False
        # Stale completion for another turnId is ignored.
        assert tracker.feed_update({
            'sessionUpdate': 'state_update',
            'state': 'idle',
            'turnId': 'turn-old',
            'stopReason': 'cancelled',
        }) is False
        assert not tracker.is_idle

        async def deliver_idle():
            await asyncio.sleep(0.01)
            assert tracker.feed_update({
                'sessionId': 'S1',
                'update': {
                    'sessionUpdate': 'state_update',
                    'state': 'idle',
                    'turnId': 'turn-42',
                    'stopReason': 'end_turn',
                    'usage': {'inputTokens': 10, 'outputTokens': 4},
                    'background': False,
                },
            }) is True

        feeder = asyncio.create_task(deliver_idle())
        result = await tracker.wait_idle(timeout=1.0)
        await feeder
        assert result == {
            'stopReason': 'end_turn',
            'usage': {'inputTokens': 10, 'outputTokens': 4},
            'background': False,
            'turnId': 'turn-42',
        }

    asyncio.run(scenario())


def test_turn_state_tracker_v2_race_idle_before_prompt_reply():
    async def scenario():
        tracker = acp.AcpTurnStateTracker(generation=acp.ACP_V2)
        tracker.begin_prompt()
        # Idle arrives before session/prompt RPC response finishes unpacking.
        assert tracker.feed_update({'sessionUpdate': 'state_update', 'state': 'idle', 'stopReason': 'end_turn'}) is True
        res = await tracker.finish_prompt({'accepted': True, 'turnId': 'turn-race'}, timeout=0.5)
        assert res['stopReason'] == 'end_turn'
        assert res['turnId'] == 'turn-race'

    asyncio.run(scenario())


def test_turn_state_tracker_turn_completed_timeout_and_fail():
    async def scenario():
        tracker = acp.AcpTurnStateTracker(generation=acp.ACP_V2)
        tracker.begin_prompt()
        tracker.handle_prompt_result({'turnId': 't2'})
        assert tracker.feed_update({'sessionUpdate': 'turn_completed', 'stopReason': 'max_tokens'}) is True
        res = await tracker.wait_idle(timeout=0.5)
        assert res['stopReason'] == 'max_tokens'

        # Timeout when no idle arrives.
        tracker.begin_prompt()
        tracker.handle_prompt_result({'accepted': True})
        with pytest.raises(TimeoutError):
            await tracker.wait_idle(timeout=0.02)

        # Transport failure wakes wait_idle immediately.
        async def fail_soon():
            await asyncio.sleep(0.01)
            tracker.fail(RuntimeError('process exited'))

        task = asyncio.create_task(fail_soon())
        with pytest.raises(RuntimeError, match='process exited'):
            await tracker.wait_idle(timeout=1.0)
        await task

    asyncio.run(scenario())


# ── 4. Strict NDJSON Frame Validation ───────────────────────────────────────


def test_parse_acp_frame_valid_blank_and_malformed():
    # Blank lines -> (None, None)
    assert acp.parse_acp_frame('') == (None, None)
    assert acp.parse_acp_frame('   \r\n') == (None, None)
    assert acp.parse_acp_frame(b'\t\n') == (None, None)

    # Valid JSON-RPC 2.0 request, notification, result, error
    req, err = acp.parse_acp_frame('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')
    assert err is None and req == {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}

    notif, err = acp.parse_acp_frame(b'{"jsonrpc":"2.0","method":"session/update","params":{}}\n')
    assert err is None and notif['method'] == 'session/update'

    resp, err = acp.parse_acp_frame('{"jsonrpc":"2.0","id":2,"result":{"sessionId":"S1"}}')
    assert err is None and resp['result']['sessionId'] == 'S1'

    err_resp, err = acp.parse_acp_frame('{"jsonrpc":"2.0","id":3,"error":{"code":-32601,"message":"nope"}}')
    assert err is None and err_resp['error']['code'] == -32601

    # JSON-RPC 2.0 parse error response with null id and id == 0 result response are valid
    null_err, err = acp.parse_acp_frame('{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"parse"}}')
    assert err is None and null_err['id'] is None
    zero_res, err = acp.parse_acp_frame('{"jsonrpc":"2.0","id":0,"result":{}}')
    assert err is None and zero_res['id'] == 0

    # Response with both result and error is invalid in strict mode
    both, err = acp.parse_acp_frame('{"jsonrpc":"2.0","id":1,"result":{},"error":{"code":-1,"message":"x"}}')
    assert both is None and err is not None

    # Malformed non-JSON noise -> error in strict mode, ignored in non-strict mode
    frame, err = acp.parse_acp_frame('INFO: agent starting up...')
    assert frame is None and err is not None and 'malformed JSON' in err
    assert acp.parse_acp_frame('INFO: agent starting up...', strict=False) == (None, None)

    # Truncated JSON
    frame, err = acp.parse_acp_frame('{"jsonrpc":"2.0","id":1')
    assert frame is None and err is not None

    # Non-object JSON
    frame, err = acp.parse_acp_frame('[1, 2, 3]')
    assert frame is None and err is not None and 'JSON object' in err

    # Missing jsonrpc version or missing method/result/error
    frame, err = acp.parse_acp_frame('{"id": 1, "result": {}}')
    assert frame is None and err is not None and 'jsonrpc' in err
    # Lenient mode still allows non-jsonrpc dicts
    frame_lax, err_lax = acp.parse_acp_frame('{"id": 1, "result": {}}', strict=False)
    assert err_lax is None and frame_lax == {'id': 1, 'result': {}}

    frame, err = acp.parse_acp_frame('{"jsonrpc":"2.0","foo":"bar"}')
    assert frame is None and err is not None

    # Invalid request id type in strict mode
    frame, err = acp.parse_acp_frame('{"jsonrpc":"2.0","id":true,"method":"ping"}')
    assert frame is None and err is not None and "'id'" in err

    # Invalid UTF-8 bytes
    frame, err = acp.parse_acp_frame(b'\xff\xfe')
    assert frame is None and err is not None and 'UTF-8' in err


# ── 5. MCP-over-ACP Client Bridge ───────────────────────────────────────────


def test_mcp_over_acp_bridge_full_lifecycle_in_process():
    async def scenario():
        calls: list[tuple[str, dict]] = []
        approvals: list[tuple[str, dict]] = []

        async def call_tool(name: str, args: dict):
            calls.append((name, args))
            if name == 'MemorySearch':
                return (
                    f"found:{args.get('q')}",
                    True,
                    ['data:image/png;base64,iVBORw0KGgo='],
                )
            if name == 'Explode':
                raise RuntimeError('kaboom')
            return ('nope', False)

        async def approve(tool_name: str, payload: dict):
            approvals.append((tool_name, payload))
            return (tool_name != 'Bash', 'blocked shell')

        bridge = acp.McpOverAcpBridge(
            tools=[
                {
                    'name': 'memory_search',
                    'source_name': 'MemorySearch',
                    'description': 'Search memory',
                    'input_schema': {'type': 'object', 'properties': {'q': {'type': 'string'}}},
                },
                {
                    'name': 'explode',
                    'source_name': 'Explode',
                    'description': 'Fails',
                    'input_schema': {'type': 'object', 'properties': {}},
                },
            ],
            call_tool=call_tool,
            approve=approve,
        )

        # Reject disallowed server
        with pytest.raises(acp.AcpRpcError) as exc_info:
            await bridge.handle_request('mcp/connect', {'serverId': 'evil-server'})
        assert exc_info.value.code == -32602

        # Connect allowed Cognitrix server
        connected = await bridge.handle_request('mcp/connect', {'serverId': 'cognitrix', 'sessionId': 'S1'})
        conn_id = connected['connectionId']
        assert conn_id in bridge.active_connections

        # initialize
        init_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'initialize',
                'params': {'protocolVersion': '2025-03-26'},
            },
        })
        assert init_res['response']['id'] == 1
        assert init_res['response']['result']['serverInfo']['name'] == 'cognitrix'
        assert init_res['response']['result']['protocolVersion'] == '2025-03-26'

        # notifications/initialized (no id -> empty dict, no response envelope)
        notif_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
        })
        assert notif_res == {}

        # ping
        ping_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {'jsonrpc': '2.0', 'id': 2, 'method': 'ping'},
        })
        assert ping_res == {'response': {'jsonrpc': '2.0', 'id': 2, 'result': {}}}

        # tools/list
        list_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'},
        })
        listed_tools = list_res['response']['result']['tools']
        assert [t['name'] for t in listed_tools] == ['memory_search', 'explode', 'approve']
        assert listed_tools[0]['inputSchema'] == {'type': 'object', 'properties': {'q': {'type': 'string'}}}
        assert bridge.listed is True

        # tools/call (with image attachment)
        call_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {
                'jsonrpc': '2.0',
                'id': 4,
                'method': 'tools/call',
                'params': {'name': 'memory_search', 'arguments': {'q': 'acp'}},
            },
        })
        result = call_res['response']['result']
        assert result['isError'] is False
        assert result['content'] == [
            {'type': 'text', 'text': 'found:acp'},
            {'type': 'image', 'mimeType': 'image/png', 'data': 'iVBORw0KGgo='},
        ]
        assert calls == [('MemorySearch', {'q': 'acp'})]

        # tools/call -> approve tool (allow & deny)
        allow_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {
                'jsonrpc': '2.0',
                'id': 5,
                'method': 'tools/call',
                'params': {'name': 'approve', 'arguments': {'tool_name': 'Write', 'input': {'path': 'a.py'}}},
            },
        })
        assert json.loads(allow_res['response']['result']['content'][0]['text']) == {
            'behavior': 'allow',
            'updatedInput': {'path': 'a.py'},
        }

        deny_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {
                'jsonrpc': '2.0',
                'id': 6,
                'method': 'tools/call',
                'params': {'name': 'approve', 'arguments': {'tool_name': 'Bash', 'input': {'command': 'rm -rf'}}},
            },
        })
        assert json.loads(deny_res['response']['result']['content'][0]['text']) == {
            'behavior': 'deny',
            'message': 'blocked shell',
        }
        assert len(approvals) == 2

        # tools/call -> unknown tool & raising tool
        unknown_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {
                'jsonrpc': '2.0',
                'id': 7,
                'method': 'tools/call',
                'params': {'name': 'missing_tool', 'arguments': {}},
            },
        })
        assert unknown_res['response']['result']['isError'] is True

        err_tool_res = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {
                'jsonrpc': '2.0',
                'id': 8,
                'method': 'tools/call',
                'params': {'name': 'explode', 'arguments': {}},
            },
        })
        assert err_tool_res['response']['result']['isError'] is True
        assert 'kaboom' in err_tool_res['response']['result']['content'][0]['text']

        # Unknown MCP method -> JSON-RPC -32601 inside response
        bad_method = await bridge.handle_request('mcp/message', {
            'connectionId': conn_id,
            'message': {'jsonrpc': '2.0', 'id': 9, 'method': 'resources/read'},
        })
        assert bad_method['response']['error']['code'] == -32601

        # Disconnect & verify subsequent message fails
        assert await bridge.handle_request('mcp/disconnect', {'connectionId': conn_id}) == {}
        assert conn_id not in bridge.active_connections
        with pytest.raises(acp.AcpRpcError) as closed_exc:
            await bridge.handle_request('mcp/message', {
                'connectionId': conn_id,
                'message': {'jsonrpc': '2.0', 'id': 10, 'method': 'ping'},
            })
        assert closed_exc.value.code == -32602

    asyncio.run(scenario())


def test_mcp_over_acp_bridge_bounds_context_and_close_all():
    turn_var: contextvars.ContextVar[str] = contextvars.ContextVar('turn_var', default='none')

    async def scenario():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def call_tool(name: str, args: dict):
            if name == 'CheckCtx':
                return (turn_var.get(), True)
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return ('done', True)

        token = turn_var.set('turn-context-123')
        ctx = contextvars.copy_context()
        turn_var.reset(token)

        # Backed directly by an unstarted harness_bridge.Bridge (zero HTTP hop)
        raw_bridge = Bridge(
            tools=[
                {'name': 'check_ctx', 'source_name': 'CheckCtx', 'description': 'ctx', 'input_schema': {}},
                {'name': 'hang', 'source_name': 'Hang', 'description': 'hang', 'input_schema': {}},
            ],
            call_tool=call_tool,
            context=ctx,
        )
        mcp_bridge = acp.McpOverAcpBridge(raw_bridge)

        # Enforce max 16 concurrent connections
        ids = []
        for _ in range(acp.MAX_MCP_CONNECTIONS):
            res = await mcp_bridge.connect({'name': 'cognitrix'})
            ids.append(res['connectionId'])
        assert len(mcp_bridge.active_connections) == 16

        with pytest.raises(acp.AcpRpcError) as cap_exc:
            await mcp_bridge.connect({'name': 'cognitrix'})
        assert cap_exc.value.code == -32000

        # Freeing one slot allows a new connection
        await mcp_bridge.disconnect({'connectionId': ids.pop()})
        extra = await mcp_bridge.connect({'name': 'cognitrix'})
        ids.append(extra['connectionId'])

        # Verify contextvars propagation and Bridge.listed update
        await mcp_bridge.message({
            'connectionId': ids[0],
            'message': {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
        })
        assert raw_bridge.listed is True

        ctx_res = await mcp_bridge.message({
            'connectionId': ids[0],
            'message': json.dumps({
                'jsonrpc': '2.0',
                'id': 2,
                'method': 'tools/call',
                'params': {'name': 'check_ctx', 'arguments': {}},
            }),
        })
        assert ctx_res['response']['result']['content'][0]['text'] == 'turn-context-123'

        # Oversized message rejected
        small_bridge = acp.McpOverAcpBridge(raw_bridge, max_message_bytes=1024)
        c_small = (await small_bridge.connect({'serverId': 'cognitrix'}))['connectionId']
        with pytest.raises(acp.AcpRpcError) as size_exc:
            await small_bridge.message({
                'connectionId': c_small,
                'message': {'jsonrpc': '2.0', 'id': 1, 'method': 'ping', 'params': {'pad': 'x' * 2048}},
            })
        assert size_exc.value.code == -32602
        small_bridge.close_all()

        # In-flight tool call is cancelled on close_all()
        hanging = asyncio.create_task(mcp_bridge.message({
            'connectionId': ids[0],
            'message': {
                'jsonrpc': '2.0',
                'id': 3,
                'method': 'tools/call',
                'params': {'name': 'hang', 'arguments': {}},
            },
        }))
        await started.wait()
        mcp_bridge.close_all()
        assert mcp_bridge.closed is True
        assert mcp_bridge.active_connections == ()
        with pytest.raises(asyncio.CancelledError):
            await hanging
        assert cancelled.is_set()

        # New connects rejected after close_all()
        with pytest.raises(acp.AcpRpcError) as post_close:
            await mcp_bridge.connect({'serverId': 'cognitrix'})
        assert post_close.value.code == -32000

    asyncio.run(scenario())


def test_mcp_over_acp_handle_request_unknown_method():
    async def scenario():
        bridge = acp.McpOverAcpBridge()
        with pytest.raises(acp.AcpRpcError) as exc_info:
            await bridge.handle_request('mcp/unknown', {})
        assert exc_info.value.code == -32601

    asyncio.run(scenario())


def test_mcp_over_acp_validation_and_disconnect_cancels_inflight():
    async def scenario():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def slow_tool(name: str, args: dict):
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return ('done', True)

        bridge = acp.McpOverAcpBridge(
            tools=[{'name': 'slow', 'source_name': 'slow', 'description': 'slow', 'input_schema': {}}],
            call_tool=slow_tool,
        )
        cid = (await bridge.connect({'serverId': 'cognitrix'}))['connectionId']

        # Invalid tools/call params return JSON-RPC -32602 inside response.error
        bad_name = await bridge.message({
            'connectionId': cid,
            'message': {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'arguments': {}}},
        })
        assert bad_name['response']['error']['code'] == -32602

        bad_args = await bridge.message({
            'connectionId': cid,
            'message': {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'slow', 'arguments': 'nope'}},
        })
        assert bad_args['response']['error']['code'] == -32602

        # Disconnecting a single connection cancels its in-flight call
        inflight = asyncio.create_task(bridge.message({
            'connectionId': cid,
            'message': {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'slow', 'arguments': {}}},
        }))
        await started.wait()
        assert await bridge.disconnect({'connectionId': cid}) == {}
        with pytest.raises(asyncio.CancelledError):
            await inflight
        assert cancelled.is_set()

    asyncio.run(scenario())


def test_turn_state_tracker_from_capabilities_and_error_state():
    async def scenario():
        caps = acp.AcpCapabilities(generation=acp.ACP_V2, supports_async_prompt=True)
        tracker = acp.AcpTurnStateTracker.from_capabilities(caps)
        tracker.begin_prompt()
        assert tracker.handle_prompt_result({'accepted': True}) is False
        assert tracker.feed_update({
            'sessionUpdate': 'state_update',
            'state': 'failed',
            'error': {'message': 'rate limited'},
        }) is True
        res = await tracker.wait_idle(timeout=0.5)
        assert res['stopReason'] == 'error'
        assert res['error'] == {'message': 'rate limited'}

        # Subsequent state_update: idle without explicit stopReason does not clobber turn_completed stopReason.
        tracker.begin_prompt()
        tracker.handle_prompt_result({'accepted': True, 'turnId': 't3'})
        assert tracker.feed_update({'sessionUpdate': 'turn_completed', 'stopReason': 'max_tokens'}) is True
        assert tracker.feed_update({'sessionUpdate': 'state_update', 'state': 'idle'}) is True
        res2 = await tracker.wait_idle(timeout=0.5)
        assert res2['stopReason'] == 'max_tokens'
        assert res2['turnId'] == 't3'

    asyncio.run(scenario())


def test_mcp_over_acp_connect_accepts_id_alias():
    async def scenario():
        bridge = acp.McpOverAcpBridge()
        res = await bridge.connect({'id': 'cognitrix'})
        assert res['connectionId'] in bridge.active_connections
        bridge.close_all()

    asyncio.run(scenario())
