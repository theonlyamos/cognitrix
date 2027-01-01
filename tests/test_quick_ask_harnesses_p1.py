"""Phase 1 unit tests: shared harness parsing, custom ACP headless completion,
true incremental streaming, routing helpers, and Quick Ask / Skydive settings."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import sys
import textwrap
from contextlib import aclosing
from pathlib import Path

import pytest

from cognitrix import app_settings
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import acp_registry, backup, harness, harness_pool, side
from cognitrix.providers.base import LLM
from cognitrix.tasks import accounting
from cognitrix.tasks.budget import BudgetLedger, TaskBudget
from cognitrix.utils.llm_response import LLMResponse

posix_only = pytest.mark.skipif(os.name == 'nt', reason='uses a POSIX script as a fake CLI')

_PNG_1X1 = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
)
_PNG_DATA_URI = 'data:image/png;base64,' + base64.b64encode(_PNG_1X1).decode('ascii')


def _make_fake_cli(tmp_path: Path, name: str, script_body: str) -> str:
    path = tmp_path / name
    path.write_text(f'#!{sys.executable}\n{textwrap.dedent(script_body)}', encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


@pytest.fixture
def isolated_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(app_settings, 'settings_file', lambda: tmp_path / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_env_fallback', False)
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(app_settings, '_overrides', {})
    return tmp_path / 'app_settings.json'


def _register_custom_acp(
    tmp_path: Path,
    slug: str = 'my-agent',
    *,
    command: str,
    models: list[str] | None = None,
    enabled: bool = True,
    label: str = 'My ACP Agent',
) -> acp_registry.CustomAcpHarness:
    return acp_registry.save_custom_harness({
        'id': slug,
        'label': label,
        'command': command,
        'args': ['--acp'],
        'models': models if models is not None else ['acp-fast-1', 'acp-pro-1'],
        'enabled': enabled,
    })


# =============================================================================
# 1. backup.parse_choice() & side._parse_preferred() parity
# =============================================================================

@pytest.mark.parametrize(
    'raw,expected',
    [
        (None, ('', '')),
        ('', ('', '')),
        ('   ', ('', '')),
        ('acp:my-agent', ('acp:my-agent', '')),
        ('acp:my-agent:model-x', ('acp:my-agent', 'model-x')),
        ('acp:my-agent/model-x', ('acp:my-agent', 'model-x')),
        ('acp:my-agent:org/model-x', ('acp:my-agent', 'org/model-x')),
        ('acp:my-agent:ollama:qwen3:8b', ('acp:my-agent', 'ollama:qwen3:8b')),
        ('ACP:My-Agent:Model-X', ('acp:my-agent', 'Model-X')),
        ('ACP:My-Agent/Model-X', ('acp:my-agent', 'Model-X')),
        ('acp:', ('', '')),
        ('acp:   ', ('', '')),
        ('acp::model', ('', '')),
        ('acp:/model', ('', '')),
        ('acp:   :model', ('', '')),
        ('anthropic:claude-haiku-5-5', ('anthropic', 'claude-haiku-5-5')),
        ('claude-code:claude-haiku-5-5', ('claude-code', 'claude-haiku-5-5')),
        ('codex:gpt-5.4-mini', ('codex', 'gpt-5.4-mini')),
        ('openai', ('openai', '')),
        ('openrouter:google/gemini-3.5-flash-lite', ('openrouter', 'google/gemini-3.5-flash-lite')),
    ],
)
def test_parse_choice_handles_acp_and_standard_identifiers(raw, expected):
    assert backup.parse_choice(raw) == expected
    assert side._parse_preferred(raw) == expected


# =============================================================================
# 2. harness.can_complete_headless() for custom acp:*
# =============================================================================

@posix_only
def test_can_complete_headless_custom_acp_rules(isolated_settings, tmp_path, monkeypatch):
    fake_bin = _make_fake_cli(tmp_path, 'fake-acp-bin', 'import sys; sys.exit(0)\n')
    _register_custom_acp(tmp_path, 'my-agent', command=fake_bin, enabled=True)
    _register_custom_acp(tmp_path, 'disabled-agent', command=fake_bin, enabled=False)

    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    # Enabled + installed custom ACP harness is allowed when strict_tool_free=False.
    ok, prog = harness.can_complete_headless('acp:my-agent', strict_tool_free=False)
    assert ok is True
    assert prog == fake_bin

    # strict_tool_free=True strictly rejects custom acp:*.
    ok_strict, why_strict = harness.can_complete_headless('acp:my-agent', strict_tool_free=True)
    assert ok_strict is False
    assert why_strict

    # Disabled or unregistered custom ACP harnesses are rejected.
    ok_dis, why_dis = harness.can_complete_headless('acp:disabled-agent', strict_tool_free=False)
    assert ok_dis is False and 'disabled' in why_dis.lower()

    ok_missing, why_missing = harness.can_complete_headless('acp:no-such-agent', strict_tool_free=False)
    assert ok_missing is False and 'not registered' in why_missing.lower()

    # Host CLI DENY (signed_in or caller) rejects custom ACP harnesses.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    ok_denied, why_denied = harness.can_complete_headless('acp:my-agent', strict_tool_free=False)
    assert ok_denied is False and why_denied

    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.DENY)
    ok_caller, why_caller = harness.can_complete_headless('acp:my-agent', strict_tool_free=False)
    assert ok_caller is False and why_caller

    # Uninstalled command is rejected.
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness, 'find_program', lambda _k: None)
    ok_not_inst, why_not_inst = harness.can_complete_headless('acp:my-agent', strict_tool_free=False)
    assert ok_not_inst is False and 'not installed' in why_not_inst.lower()


# =============================================================================
# 3. complete_acp_headless() — tempdir, deny-all approver, native images,
#    incremental on_delta, max_chars, usage accounting, cleanup
# =============================================================================

def _fake_acp_server_script(capture_path: Path, *, ask_permission: bool = True, sleep_between: float = 0.0) -> str:
    return f"""
    import json, os, sys, time

    capture = {{
        'cwd': os.getcwd(),
        'cwd_entries_at_start': sorted(os.listdir(os.getcwd())),
        'argv': sys.argv,
        'initialize': None,
        'session_new': None,
        'prompt_blocks': None,
        'permission_reply': None,
    }}
    capture_file = {str(capture_path)!r}

    def send(msg):
        sys.stdout.write(json.dumps(msg) + '\\n')
        sys.stdout.flush()

    def flush_capture():
        with open(capture_file, 'w', encoding='utf-8') as fh:
            json.dump(capture, fh)

    pending_perm_id = None
    prompt_rid = None

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        method = msg.get('method')
        rid = msg.get('id')
        params = msg.get('params') or {{}}

        if method == 'initialize':
            capture['initialize'] = params
            flush_capture()
            send({{
                'jsonrpc': '2.0',
                'id': rid,
                'result': {{
                    'protocolVersion': 1,
                    'agentInfo': {{'name': 'fake-acp', 'version': '1.0.0'}},
                    'agentCapabilities': {{
                        'promptCapabilities': {{'image': True}},
                        'mcpCapabilities': {{'http': False}},
                    }},
                }},
            }})
        elif method == 'session/new':
            capture['session_new'] = params
            flush_capture()
            send({{'jsonrpc': '2.0', 'id': rid, 'result': {{'sessionId': 'acp-sess-1'}}}})
        elif method == 'session/prompt':
            capture['prompt_blocks'] = params.get('prompt')
            flush_capture()
            prompt_rid = rid
            if {ask_permission!r}:
                pending_perm_id = 9001
                send({{
                    'jsonrpc': '2.0',
                    'id': pending_perm_id,
                    'method': 'session/request_permission',
                    'params': {{
                        'sessionId': 'acp-sess-1',
                        'toolCall': {{
                            'toolCallId': 'tc-1',
                            'kind': 'execute',
                            'title': 'Run bash',
                            'rawInput': {{'command': 'echo nope'}},
                        }},
                        'options': [
                            {{'optionId': 'allow-1', 'kind': 'allow_once', 'name': 'Allow'}},
                            {{'optionId': 'reject-1', 'kind': 'reject_once', 'name': 'Reject'}},
                        ],
                    }},
                }})
            else:
                send({{
                    'jsonrpc': '2.0',
                    'method': 'session/update',
                    'params': {{
                        'sessionId': 'acp-sess-1',
                        'update': {{'sessionUpdate': 'agent_message_chunk', 'content': {{'type': 'text', 'text': 'hello '}}}},
                    }},
                }})
                if {sleep_between!r} > 0:
                    time.sleep({sleep_between!r})
                send({{
                    'jsonrpc': '2.0',
                    'method': 'session/update',
                    'params': {{
                        'sessionId': 'acp-sess-1',
                        'update': {{'sessionUpdate': 'agent_message_chunk', 'content': {{'type': 'text', 'text': 'acp world'}}}},
                    }},
                }})
                send({{
                    'jsonrpc': '2.0',
                    'id': prompt_rid,
                    'result': {{
                        'stopReason': 'end_turn',
                        'usage': {{'inputTokens': 21, 'outputTokens': 9}},
                    }},
                }})
        elif rid == pending_perm_id and method is None:
            capture['permission_reply'] = msg.get('result')
            flush_capture()
            send({{
                'jsonrpc': '2.0',
                'method': 'session/update',
                'params': {{
                    'sessionId': 'acp-sess-1',
                    'update': {{'sessionUpdate': 'agent_message_chunk', 'content': {{'type': 'text', 'text': 'part1-'}}}},
                }},
            }})
            if {sleep_between!r} > 0:
                time.sleep({sleep_between!r})
            send({{
                'jsonrpc': '2.0',
                'method': 'session/update',
                'params': {{
                    'sessionId': 'acp-sess-1',
                    'update': {{'sessionUpdate': 'agent_message_chunk', 'content': {{'type': 'text', 'text': 'part2'}}}},
                }},
            }})
            send({{
                'jsonrpc': '2.0',
                'id': prompt_rid,
                'result': {{
                    'stopReason': 'end_turn',
                    'usage': {{'inputTokens': 15, 'outputTokens': 7}},
                }},
            }})
    """


@posix_only
@pytest.mark.asyncio
async def test_complete_acp_headless_tempdir_deny_all_images_streaming_and_cleanup(
    isolated_settings, tmp_path, monkeypatch,
):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    capture = tmp_path / 'acp-capture.json'
    fake_bin = _make_fake_cli(tmp_path, 'fake-acp-agent', _fake_acp_server_script(capture, ask_permission=True))
    _register_custom_acp(tmp_path, 'my-agent', command=fake_bin, models=['acp-fast-1'])

    deltas: list[str] = []

    async def on_delta(chunk: str) -> None:
        deltas.append(chunk)

    # Dispatch through complete_headless('acp:my-agent', ...) to verify routing too!
    resp = await harness.complete_headless(
        'acp:my-agent',
        'acp-fast-1',
        'Describe the attached image.',
        system='Be crisp.',
        images=[_PNG_1X1],
        max_chars=100,
        on_delta=on_delta,
    )

    assert resp.error is None
    assert resp.llm_response == 'part1-part2'
    assert resp.finish_reason == 'stop'
    assert resp.usage == {
        'prompt_tokens': 15,
        'completion_tokens': 7,
        'cached_tokens': 0,
        'cache_write_tokens': 0,
    }
    assert deltas == ['part1-', 'part2']

    info = json.loads(capture.read_text(encoding='utf-8'))
    # Empty tempdir (only the staged image file existed during the run) and removed in finally.
    assert not Path(info['cwd']).exists()
    assert len(info['cwd_entries_at_start']) == 1  # only the staged PNG inside tmp_dir
    # NO MCP servers, NO mcpOverAcp.
    assert info['session_new']['mcpServers'] == []
    init_caps = info['initialize'].get('capabilities') or {}
    assert not init_caps.get('mcpOverAcp')
    # Native ACP image block was sent in session/prompt!
    image_blocks = [b for b in info['prompt_blocks'] if b.get('type') == 'image']
    assert len(image_blocks) == 1
    assert image_blocks[0]['mimeType'] == 'image/png'
    assert base64.b64decode(image_blocks[0]['data']) == _PNG_1X1
    # Permission request was rejected by the deny-all approver!
    assert info['permission_reply'] == {'outcome': {'outcome': 'selected', 'optionId': 'reject-1'}}
    # Confirm deny-all approver message directly.
    allowed, reason = await harness._headless_deny_all_approver('Bash', {'command': 'ls'})
    assert allowed is False
    assert reason == 'Tools are disabled in headless mode.'
    # Confirm pool cleaned up cleanly (no leaked active or idle processes).
    assert harness_pool.pool.active_count(fake_bin, key='acp:my-agent') == 0
    assert harness_pool.pool.idle_count(fake_bin, key='acp:my-agent') == 0


@posix_only
@pytest.mark.asyncio
async def test_complete_acp_headless_strict_tool_free_rejected_and_max_chars(
    isolated_settings, tmp_path, monkeypatch,
):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    capture = tmp_path / 'acp-trunc.json'
    fake_bin = _make_fake_cli(tmp_path, 'fake-acp-trunc', _fake_acp_server_script(capture, ask_permission=False))
    _register_custom_acp(tmp_path, 'my-agent', command=fake_bin, models=['acp-fast-1'])

    # strict_tool_free=True must reject custom acp:* without spawning.
    rejected = await harness.complete_headless('acp:my-agent', 'acp-fast-1', 'hi', strict_tool_free=True)
    assert rejected.error and not capture.exists()

    # max_chars truncates both on_delta stream and final LLMResponse.
    deltas: list[str] = []

    async def on_delta(chunk: str) -> None:
        deltas.append(chunk)

    resp = await harness.complete_acp_headless(
        'acp:my-agent',
        'acp-fast-1',
        'say hello',
        max_chars=8,
        on_delta=on_delta,
    )
    assert resp.error is None
    assert resp.llm_response == 'hello ac'
    assert ''.join(deltas) == 'hello ac'
    info = json.loads(capture.read_text(encoding='utf-8'))
    assert not Path(info['cwd']).exists()


# =============================================================================
# 4. Built-in harness incremental on_delta streaming in complete_headless()
# =============================================================================

@posix_only
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'provider,model,line1,line2,expected',
    [
        (
            'claude-code',
            'claude-haiku-5-5',
            {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'alpha '}}},
            {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'beta'}}},
            'alpha beta',
        ),
        (
            'copilot-cli',
            'gpt-5.4-mini',
            {'type': 'assistant.message_delta', 'data': {'deltaContent': 'alpha '}},
            {'type': 'assistant.message_delta', 'data': {'deltaContent': 'beta'}},
            'alpha beta',
        ),
        (
            'antigravity-cli',
            'gemini-3.8-flash-medium',
            {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'alpha '}},
            {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'beta'}},
            'alpha beta',
        ),
        (
            'codex',
            'gpt-5.4-mini',
            {'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'alpha'}},
            {'type': 'item.completed', 'item': {'id': 'm2', 'type': 'agent_message', 'text': 'beta'}},
            'alpha\n\nbeta',
        ),
        (
            'opencode',
            'anthropic/claude-haiku-5-5',
            {'type': 'text', 'sessionID': 'o1', 'part': {'text': 'alpha'}},
            {'type': 'text', 'sessionID': 'o1', 'part': {'text': 'beta'}},
            'alpha\n\nbeta',
        ),
    ],
)
async def test_complete_headless_streams_on_delta_before_eof_all_five_harnesses(
    tmp_path, monkeypatch, provider, model, line1, line2, expected,
):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    gate_file = tmp_path / f'gate-{provider}.flag'
    argv_file = tmp_path / f'argv-{provider}.json'
    fake_bin = _make_fake_cli(
        tmp_path,
        f'fake-stream-{provider}',
        f"""
        import json, os, sys, time
        _ = sys.stdin.read()
        with open({str(argv_file)!r}, 'w', encoding='utf-8') as fh:
            json.dump(sys.argv, fh)
        print(json.dumps({line1!r}), flush=True)
        # Wait until the consumer signals it already received chunk 1!
        deadline = time.monotonic() + 5.0
        while not os.path.exists({str(gate_file)!r}) and time.monotonic() < deadline:
            time.sleep(0.01)
        print(json.dumps({line2!r}), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == provider else None)

    received: list[str] = []

    async def on_delta(chunk: str) -> None:
        received.append(chunk)
        if len(received) == 1:
            # Release the child process ONLY after chunk 1 arrived incrementally!
            gate_file.write_text('go', encoding='utf-8')

    resp = await harness.complete_headless(provider, model, 'stream test', on_delta=on_delta, timeout=10.0)
    assert resp.error is None
    assert gate_file.exists(), f'{provider} did not emit chunk 1 before EOF!'
    assert len(received) == 2
    assert ''.join(received) == expected
    assert resp.llm_response == expected

    if provider == 'claude-code':
        argv = json.loads(argv_file.read_text(encoding='utf-8'))
        assert '--include-partial-messages' in argv


# =============================================================================
# 5. HeadlessHarnessLLM.__call__(..., stream=True) — true streaming,
#    wrap_llm_result accounting, early consumer cancellation, buffered parity
# =============================================================================

@pytest.mark.asyncio
async def test_headless_harness_llm_true_streaming_and_accounting(monkeypatch):
    release_second = asyncio.Event()
    finished = asyncio.Event()

    async def fake_complete(provider, model, prompt, *, on_delta=None, **kw):
        assert on_delta is not None
        await on_delta('Hello ')
        # Block until the consumer has actually received 'Hello '!
        await asyncio.wait_for(release_second.wait(), timeout=5.0)
        await on_delta('world!')
        finished.set()
        return LLMResponse(
            chunks=['Hello world!'],
            error=None,
            usage={'prompt_tokens': 30, 'completion_tokens': 12},
            finish_reason='stop',
        )

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)

    llm = side.HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast')

    ledger = BudgetLedger(TaskBudget(max_tokens=100_000, max_llm_calls=10))
    async with accounting.task_accounting_scope(ledger, actor_key='u1'):
        async with accounting.capture_task_usage() as captured:
            stream_it = await llm([{'role': 'user', 'content': 'hi'}], stream=True)
            chunks: list[LLMResponse] = []
            async for item in stream_it:
                chunks.append(item)
                if len(chunks) == 1:
                    # Proof of true incremental streaming: chunk 1 arrived BEFORE
                    # fake_complete finished!
                    assert not finished.is_set()
                    assert item.current_chunk == 'Hello '
                    assert item.llm_response == 'Hello '
                    release_second.set()

    assert finished.is_set()
    assert [c.current_chunk for c in chunks] == ['Hello ', 'world!', '']
    assert chunks[-1].llm_response == 'Hello world!'
    assert chunks[-1].usage == {'prompt_tokens': 30, 'completion_tokens': 12}
    assert chunks[-1].finish_reason == 'stop'
    # Usage accounting recorded real tokens through wrap_llm_result(..., stream=True).
    assert captured.prompt_tokens == 30
    assert captured.completion_tokens == 12
    assert captured.llm_calls == 1


@pytest.mark.asyncio
async def test_headless_harness_llm_stream_early_cancel_cleans_up_task(monkeypatch):
    cancelled = asyncio.Event()
    never_done = asyncio.Event()

    async def fake_complete(provider, model, prompt, *, on_delta=None, **kw):
        try:
            assert on_delta is not None
            await on_delta('first-chunk')
            await never_done.wait()
            return LLMResponse(chunks=['first-chunk'], finish_reason='stop')
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)

    llm = side.HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast')
    stream_it = await llm([{'role': 'user', 'content': 'hi'}], stream=True)

    got: list[str] = []
    async with aclosing(stream_it) as closer:
        async for item in closer:
            got.append(item.current_chunk)
            break  # Consumer exits after first chunk!

    await asyncio.wait_for(cancelled.wait(), timeout=2.0)
    assert got == ['first-chunk']


@pytest.mark.asyncio
async def test_headless_harness_llm_buffered_and_json_mode_parity(monkeypatch):
    seen_on_delta: list[object] = []

    async def fake_complete(provider, model, prompt, *, on_delta=None, **kw):
        seen_on_delta.append(on_delta)
        return LLMResponse(
            chunks=['```json\n{"answer": 42}\n```'],
            usage={'prompt_tokens': 10, 'completion_tokens': 5},
            finish_reason='stop',
        )

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)

    llm = side.HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast')

    # stream=False -> buffered, no on_delta.
    r_buf = await llm([{'role': 'user', 'content': 'q'}], stream=False)
    assert r_buf.error is None
    assert '42' in r_buf.llm_response
    assert seen_on_delta[-1] is None

    # stream=True + json_mode=True -> buffered with fence stripping, single yielded chunk.
    stream_json = await llm(
        [{'role': 'user', 'content': 'q'}],
        stream=True,
        response_format={'type': 'json_object'},
    )
    items = [c async for c in stream_json]
    assert len(items) == 1
    assert json.loads(items[0].llm_response) == {'answer': 42}
    assert items[0].current_chunk == items[0].llm_response
    assert seen_on_delta[-1] is None


# =============================================================================
# 6. side._resolve_headless_cli_llm() & harness_model_for_tier() for acp:*
# =============================================================================

@posix_only
def test_resolve_headless_cli_llm_and_model_for_tier_custom_acp(isolated_settings, tmp_path, monkeypatch):
    from cognitrix.usage import harness_limits

    fake_bin = _make_fake_cli(tmp_path, 'fake-acp-side', 'import sys; sys.exit(0)\n')
    _register_custom_acp(tmp_path, 'my-agent', command=fake_bin, models=['acp-default-model', 'acp-big-model'])

    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    monkeypatch.setattr(harness_limits, 'blocking', lambda _k, _m: {'blocked': False, 'denied': False, 'back_at': None})
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])

    # harness_model_for_tier falls back to spec.models[0] or source_model for custom acp:*.
    assert side.harness_model_for_tier('acp:my-agent', 'fast') == 'acp-default-model'
    assert side.harness_model_for_tier('acp:my-agent', 'fast', source_model='acp-custom-src') == 'acp-custom-src'

    # Explicit preferred='acp:my-agent:explicit-m' resolves HeadlessHarnessLLM.
    wrapped_pref, why = side._resolve_headless_cli_llm(
        None,
        preferred='acp:my-agent:explicit-m',
        tier='fast',
        strict_tool_free=False,
    )
    assert why == '' and isinstance(wrapped_pref, side.HeadlessHarnessLLM)
    assert (wrapped_pref.provider, wrapped_pref.model) == ('acp:my-agent', 'explicit-m')

    # Slash form also resolves cleanly.
    wrapped_slash, why_s = side._resolve_headless_cli_llm(
        None,
        preferred='acp:my-agent/slash-m',
        tier='fast',
        strict_tool_free=False,
    )
    assert why_s == '' and isinstance(wrapped_slash, side.HeadlessHarnessLLM)
    assert (wrapped_slash.provider, wrapped_slash.model) == ('acp:my-agent', 'slash-m')

    # Bare preferred='acp:my-agent' uses spec.models[0].
    wrapped_bare, why_b = side._resolve_headless_cli_llm(
        None,
        preferred='acp:my-agent',
        tier='fast',
        strict_tool_free=False,
    )
    assert why_b == '' and isinstance(wrapped_bare, side.HeadlessHarnessLLM)
    assert (wrapped_bare.provider, wrapped_bare.model) == ('acp:my-agent', 'acp-default-model')

    # Source LLM on custom acp:* resolves to itself (keeping source_model) even when
    # built-in claude-code is also installed and confirmed signed-in!
    monkeypatch.setattr(
        harness,
        'find_program',
        lambda k: fake_bin if k in ('acp:my-agent', 'claude-code') else None,
    )
    monkeypatch.setattr(
        harness_limits,
        'snapshot',
        lambda local=True: {'clis': [{'key': 'claude-code', 'plan': 'Pro', 'windows': []}]},
    )
    src_acp = LLM(provider='acp:my-agent', model='acp-big-model')
    wrapped_src, why_src = side._resolve_headless_cli_llm(src_acp, tier='fast', strict_tool_free=False)
    assert why_src == '' and isinstance(wrapped_src, side.HeadlessHarnessLLM)
    assert (wrapped_src.provider, wrapped_src.model) == ('acp:my-agent', 'acp-big-model')

    # With strict_tool_free=True, custom acp:* is skipped in favor of strict built-in claude-code.
    wrapped_strict, why_strict = side._resolve_headless_cli_llm(src_acp, tier='fast', strict_tool_free=True)
    assert why_strict == '' and isinstance(wrapped_strict, side.HeadlessHarnessLLM)
    assert wrapped_strict.provider == 'claude-code'


# =============================================================================
# 7. app_settings: COGNITRIX_QUICK_ASK_PREFER_HARNESS & updated copy
# =============================================================================

def test_quick_ask_prefer_harness_setting_and_copy(isolated_settings):
    reg = app_settings.registry()

    assert 'COGNITRIX_QUICK_ASK_PREFER_HARNESS' in reg
    pref = reg['COGNITRIX_QUICK_ASK_PREFER_HARNESS']
    assert pref.page == 'advanced'
    assert pref.group == 'Speed and computer use'
    assert pref.kind == app_settings.ON_OFF
    assert pref.default == 'true'
    assert pref.label == "Use the agent's CLI harness for Quick Ask and Skydive"
    assert app_settings.get_bool('COGNITRIX_QUICK_ASK_PREFER_HARNESS', True) is True

    app_settings.set_many({'COGNITRIX_QUICK_ASK_PREFER_HARNESS': False})
    assert app_settings.get_bool('COGNITRIX_QUICK_ASK_PREFER_HARNESS', True) is False

    fast_hands = reg['COGNITRIX_FAST_HANDS_MODEL']
    assert 'claude-code:claude-haiku-5-5' in fast_hands.help
    assert 'codex:gpt-5.4-mini' in fast_hands.help
    assert 'acp:my-agent:model' in fast_hands.help
    assert 'claude-code:claude-haiku-5-5' in fast_hands.placeholder

    qa_fast = reg['COGNITRIX_QUICK_ASK_FAST_MODEL']
    assert "agent's CLI harness fast-tier model" in qa_fast.help
    assert 'direct-API' not in qa_fast.help

    qa_model = reg['COGNITRIX_QUICK_ASK_MODEL']
    assert 'claude-code:claude-haiku-5-5' in qa_model.help
    assert 'codex:gpt-5.4-mini' in qa_model.help
    assert 'acp:my-agent:model' in qa_model.help
    assert 'claude-code:claude-haiku-5-5' in qa_model.placeholder


# =============================================================================
# 8. Wave 1 Audit Regression Tests
# =============================================================================

@posix_only
@pytest.mark.asyncio
async def test_complete_acp_headless_disables_elicitation_and_declines_live_turn_leak(
    isolated_settings, tmp_path, monkeypatch,
):
    from cognitrix.questions import broker

    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    capture = tmp_path / 'acp-elicitation.json'
    fake_bin = _make_fake_cli(
        tmp_path,
        'fake-acp-elicit',
        f"""
        import json, sys

        capture = {{'initialize': None, 'elicitation_reply': None}}
        capture_file = {str(capture)!r}

        def send(msg):
            sys.stdout.write(json.dumps(msg) + '\\n')
            sys.stdout.flush()

        def flush_capture():
            with open(capture_file, 'w', encoding='utf-8') as fh:
                json.dump(capture, fh)

        prompt_rid = None
        elicit_rid = 7777

        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            msg = json.loads(raw)
            method = msg.get('method')
            rid = msg.get('id')
            params = msg.get('params') or {{}}

            if method == 'initialize':
                capture['initialize'] = params
                flush_capture()
                send({{
                    'jsonrpc': '2.0',
                    'id': rid,
                    'result': {{
                        'protocolVersion': 2,
                        'info': {{'name': 'fake-acp', 'version': '2.0.0'}},
                        'capabilities': {{}},
                    }},
                }})
            elif method == 'session/new':
                send({{'jsonrpc': '2.0', 'id': rid, 'result': {{'sessionId': 'acp-elicit-1'}}}})
            elif method == 'session/prompt':
                prompt_rid = rid
                # Send an unadvertised elicitation/create request to verify it is declined.
                send({{
                    'jsonrpc': '2.0',
                    'id': elicit_rid,
                    'method': 'elicitation/create',
                    'params': {{
                        'mode': 'form',
                        'message': 'Pick an environment',
                        'requestedSchema': {{
                            'type': 'object',
                            'properties': {{'env': {{'type': 'string'}}}},
                            'required': ['env'],
                        }},
                    }},
                }})
            elif rid == elicit_rid and method is None:
                capture['elicitation_reply'] = msg.get('result')
                flush_capture()
                send({{
                    'jsonrpc': '2.0',
                    'method': 'session/update',
                    'params': {{
                        'sessionId': 'acp-elicit-1',
                        'update': {{
                            'sessionUpdate': 'agent_message_chunk',
                            'content': {{'type': 'text', 'text': 'declined cleanly'}},
                        }},
                    }},
                }})
                send({{
                    'jsonrpc': '2.0',
                    'id': prompt_rid,
                    'result': {{'stopReason': 'end_turn'}},
                }})
        """,
    )
    _register_custom_acp(tmp_path, 'my-agent', command=fake_bin, models=['acp-fast-1'])

    # Bind a live question_turn_ctx to prove headless ACP does NOT leak into it.
    leaked_events: list[dict] = []

    async def live_emit(ev: dict) -> None:
        leaked_events.append(ev)

    # Also verify harness_pool.pool.release runs off the main event-loop thread.
    import threading

    main_thread = threading.current_thread().ident
    release_threads: list[int | None] = []
    real_release = harness_pool.pool.release

    def tracking_release(*args, **kwargs):
        release_threads.append(threading.current_thread().ident)
        return real_release(*args, **kwargs)

    monkeypatch.setattr(harness_pool.pool, 'release', tracking_release)

    ctx_token = broker.question_turn_ctx.set(broker.QuestionTurnContext(
        emit=live_emit,
        session_id='live-sess',
        stream_id='live-stream',
        user_key='user-1',
    ))
    try:
        resp = await harness.complete_acp_headless('acp:my-agent', 'acp-fast-1', 'hello', timeout=10.0)
    finally:
        broker.question_turn_ctx.reset(ctx_token)

    assert resp.error is None
    assert resp.llm_response == 'declined cleanly'
    assert leaked_events == []
    info = json.loads(capture.read_text(encoding='utf-8'))
    init = info['initialize']
    assert 'elicitation' not in (init.get('clientCapabilities') or {})
    assert 'elicitation' not in (init.get('capabilities') or {})
    assert info['elicitation_reply'] == {'action': 'decline'}
    if release_threads:
        assert all(tid != main_thread for tid in release_threads)


@pytest.mark.asyncio
async def test_headless_harness_llm_stream_early_cancel_under_accounting_scope(monkeypatch):
    cancelled = asyncio.Event()
    never_done = asyncio.Event()

    async def fake_complete(provider, model, prompt, *, on_delta=None, **kw):
        try:
            assert on_delta is not None
            await on_delta('chunk-1')
            await never_done.wait()
            return LLMResponse(chunks=['chunk-1'], finish_reason='stop')
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)

    llm = side.HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast')
    ledger = BudgetLedger(TaskBudget(max_tokens=100_000, max_llm_calls=10))
    async with accounting.task_accounting_scope(ledger, actor_key='u-cancel'):
        stream_it = await llm([{'role': 'user', 'content': 'hi'}], stream=True)
        got: list[str] = []
        async with aclosing(stream_it) as closer:
            async for item in closer:
                got.append(item.current_chunk)
                break  # Consumer cancels early under task_accounting_scope!

    await asyncio.wait_for(cancelled.wait(), timeout=2.0)
    assert got == ['chunk-1']


@posix_only
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'provider,model,lines,expected_deltas,expected_final',
    [
        # claude-code trailing message_stop does not leak '\n\n'
        (
            'claude-code',
            'claude-haiku-5-5',
            [
                {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'hello '}}},
                {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'world'}}},
                {'type': 'stream_event', 'event': {'type': 'message_stop'}},
                {'type': 'result', 'subtype': 'success', 'result': 'hello world', 'usage': {'input_tokens': 5, 'output_tokens': 2}},
            ],
            ['hello ', 'world'],
            'hello world',
        ),
        # claude-code multi-message preserves internal '\n\n' without trailing '\n\n'
        (
            'claude-code',
            'claude-haiku-5-5',
            [
                {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Para 1'}}},
                {'type': 'stream_event', 'event': {'type': 'message_stop'}},
                {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Para 2'}}},
                {'type': 'stream_event', 'event': {'type': 'message_stop'}},
                {'type': 'result', 'subtype': 'success', 'result': 'Para 1\n\nPara 2'},
            ],
            ['Para 1', '\n\n', 'Para 2'],
            'Para 1\n\nPara 2',
        ),
        # claude-code only message_stop before result still emits final_text fallback
        (
            'claude-code',
            'claude-haiku-5-5',
            [
                {'type': 'stream_event', 'event': {'type': 'message_stop'}},
                {'type': 'result', 'subtype': 'success', 'result': 'Fallback text'},
            ],
            ['Fallback text'],
            'Fallback text',
        ),
        # antigravity-cli trailing DONE does not leak '\n\n'
        (
            'antigravity-cli',
            'gemini-3.8-flash-medium',
            [
                {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'agy '}},
                {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'reply'}},
                {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE'}},
                {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'agy reply'}},
            ],
            ['agy ', 'reply'],
            'agy reply',
        ),
        # antigravity-cli only DONE before result still emits final_text fallback
        (
            'antigravity-cli',
            'gemini-3.8-flash-medium',
            [
                {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE'}},
                {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'AGY fallback'}},
            ],
            ['AGY fallback'],
            'AGY fallback',
        ),
    ],
)
async def test_complete_headless_defers_paragraph_separator_and_preserves_fallback(
    tmp_path, monkeypatch, provider, model, lines, expected_deltas, expected_final,
):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    fake_bin = _make_fake_cli(
        tmp_path,
        f'fake-sep-{provider}',
        f"""
        import json, sys
        _ = sys.stdin.read()
        for obj in {lines!r}:
            print(json.dumps(obj), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == provider else None)

    deltas: list[str] = []

    async def on_delta(chunk: str) -> None:
        deltas.append(chunk)

    resp = await harness.complete_headless(provider, model, 'test', on_delta=on_delta, timeout=10.0)
    assert resp.error is None
    assert deltas == expected_deltas
    assert ''.join(deltas) == expected_final
    assert resp.llm_response == expected_final


@pytest.mark.asyncio
async def test_stream_headless_runner_external_cancel_does_not_deadlock(monkeypatch):
    runner_started = asyncio.Event()
    runner_task_holder: list[asyncio.Task] = []

    async def fake_complete(provider, model, prompt, *, on_delta=None, **kw):
        runner_task_holder.append(asyncio.current_task())
        runner_started.set()
        await asyncio.sleep(60)
        return LLMResponse(chunks=['never'], finish_reason='stop')

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)

    async def cancel_runner_soon():
        await asyncio.wait_for(runner_started.wait(), timeout=2.0)
        runner_task_holder[0].cancel()

    canceller = asyncio.create_task(cancel_runner_soon())
    try:
        with pytest.raises(asyncio.CancelledError):
            async def consume():
                async for _ in harness.stream_headless('claude-code', 'claude-haiku-5-5', 'hi'):
                    pass
            await asyncio.wait_for(consume(), timeout=2.0)
    finally:
        await canceller


@pytest.mark.asyncio
async def test_stream_headless_sets_current_text_equal_to_current_chunk(monkeypatch):
    async def fake_complete(provider, model, prompt, *, on_delta=None, **kw):
        assert on_delta is not None
        await on_delta('part-1 ')
        await on_delta('part-2')
        return LLMResponse(
            chunks=['part-1 part-2'],
            usage={'prompt_tokens': 4, 'completion_tokens': 2},
            finish_reason='stop',
        )

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)

    yielded: list[LLMResponse] = []
    async for chunk in harness.stream_headless('claude-code', 'claude-haiku-5-5', 'hi'):
        yielded.append(chunk)

    assert len(yielded) == 3
    assert yielded[0].current_chunk == 'part-1 '
    assert yielded[0].current_text == 'part-1 '
    assert yielded[0].chunks == ['part-1 ']
    assert yielded[1].current_chunk == 'part-2'
    assert yielded[1].current_text == 'part-2'
    assert yielded[1].chunks == ['part-2']
    assert yielded[2].current_chunk == ''
    assert yielded[2].current_text == ''
    assert yielded[2].llm_response == 'part-1 part-2'
    assert yielded[2].finish_reason == 'stop'


# =============================================================================
# 9. PR #394 Codex Review Regression Tests — literal whitespace preservation
# =============================================================================

def test_parse_line_marks_only_parser_separators_as_text_separator():
    claude_stop = harness.parse_line(
        'claude-code',
        json.dumps({'type': 'stream_event', 'event': {'type': 'message_stop'}}),
    )
    assert len(claude_stop) == 1
    assert claude_stop[0].text == '\n\n'
    assert claude_stop[0].text_separator is True

    agy_done = harness.parse_line(
        'antigravity-cli',
        json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE'}}),
    )
    assert len(agy_done) == 1
    assert agy_done[0].text == '\n\n'
    assert agy_done[0].text_separator is True

    for literal in ('\n\n', '\n\n    ', '    '):
        claude_lit = harness.parse_line(
            'claude-code',
            json.dumps({
                'type': 'stream_event',
                'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': literal}},
            }),
        )
        assert len(claude_lit) == 1
        assert claude_lit[0].text == literal
        assert claude_lit[0].text_separator is False

        agy_lit = harness.parse_line(
            'antigravity-cli',
            json.dumps({
                'event': 'step_update',
                'step_update': {'step_type': 'agent_response', 'text_delta': literal},
            }),
        )
        assert len(agy_lit) == 1
        assert agy_lit[0].text == literal
        assert agy_lit[0].text_separator is False

        copilot_lit = harness.parse_line(
            'copilot-cli',
            json.dumps({'type': 'assistant.message_delta', 'data': {'deltaContent': literal}}),
        )
        assert len(copilot_lit) == 1
        assert copilot_lit[0].text == literal
        assert copilot_lit[0].text_separator is False


@posix_only
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'provider,model',
    [
        ('claude-code', 'claude-haiku-5-5'),
        ('antigravity-cli', 'gemini-3.8-flash-medium'),
        ('copilot-cli', 'gpt-5.4-mini'),
    ],
)
@pytest.mark.parametrize(
    'chunks',
    [
        ['if True:', '\n\n    ', 'print(1)'],
        ['if True:', '\n\n', '    ', 'print(1)'],
    ],
)
@pytest.mark.parametrize('with_on_delta', [True, False])
async def test_complete_headless_preserves_literal_whitespace_deltas_and_indentation(
    tmp_path, monkeypatch, provider, model, chunks, with_on_delta,
):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    lines: list[dict] = []
    if provider == 'claude-code':
        for chunk in chunks:
            lines.append({
                'type': 'stream_event',
                'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': chunk}},
            })
        lines.append({'type': 'stream_event', 'event': {'type': 'message_stop'}})
        lines.append({'type': 'result', 'subtype': 'success', 'result': 'if True:\n\n    print(1)'})
    elif provider == 'antigravity-cli':
        for chunk in chunks:
            lines.append({
                'event': 'step_update',
                'step_update': {'step_type': 'agent_response', 'text_delta': chunk},
            })
        lines.append({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE'}})
        lines.append({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'if True:\n\n    print(1)'}})
    else:
        for chunk in chunks:
            lines.append({'type': 'assistant.message_delta', 'data': {'deltaContent': chunk}})

    fake_bin = _make_fake_cli(
        tmp_path,
        f'fake-ws-{provider}-{len(chunks)}-{int(with_on_delta)}',
        f"""
        import json, sys
        _ = sys.stdin.read()
        for obj in {lines!r}:
            print(json.dumps(obj), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == provider else None)

    deltas: list[str] = []

    async def on_delta(chunk: str) -> None:
        deltas.append(chunk)

    resp = await harness.complete_headless(
        provider,
        model,
        'format code',
        on_delta=on_delta if with_on_delta else None,
        timeout=10.0,
    )
    assert resp.error is None
    assert resp.llm_response == 'if True:\n\n    print(1)'
    if with_on_delta:
        assert deltas == chunks
        assert ''.join(deltas) == 'if True:\n\n    print(1)'

