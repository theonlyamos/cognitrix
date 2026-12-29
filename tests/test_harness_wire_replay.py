"""Deterministic NDJSON wire-replay contract test suite for Cognitrix CLI harnesses.

Replays recorded wire fixtures through real ``harness.stream()``, ``harness_rpc.Peer``,
``AcpTurn``, and ``CodexTurn`` with monkeypatched ``_spawn`` and ``find_program``
(zero live CLI binaries, zero network calls, zero wall-clock sleeps).
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from cognitrix.providers import acp_registry
from cognitrix.providers import harness as h
from cognitrix.providers import harness_rpc as rpc
from cognitrix.questions.models import QuestionAnswer, QuestionSpec
from cognitrix.utils.llm_response import LLMResponse

try:
    from tests.harness_replay import (
        ContractHarness,
        InvariantViolationError,
        ReplayProcess,
        StreamInvariantChecker,
        StubSteer,
        TranscriptStep,
        load_fixture,
        load_steps,
    )
except ModuleNotFoundError:
    # Editable .venv in a git worktree can resolve `tests` to the base checkout.
    import sys

    _tests_dir = str(Path(__file__).resolve().parent)
    if _tests_dir not in sys.path:
        sys.path.insert(0, _tests_dir)
    from harness_replay import (  # type: ignore[import-not-found,no-redef]
        ContractHarness,
        InvariantViolationError,
        ReplayProcess,
        StreamInvariantChecker,
        StubSteer,
        TranscriptStep,
        load_fixture,
        load_steps,
    )


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    return tmp_path


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding='utf-8'))


def _card_terminal_states(cards: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for card in cards:
        by_id[str(card.get('id') or '')] = card
    return by_id


# ---------------------------------------------------------------------------
# 1. Claude Code stream-json contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claude_code_stream_json_contract(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Code: thinking + text deltas, tool cards, lent tool hidden,
    mid-turn steer via replay_user_messages ack, rate_limit_event recording,
    usage accounting, and session persistence."""
    steps = load_steps('claude_code_stream')
    steer = StubSteer()

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider='claude-code',
        steps=steps,
        model='claude-sonnet-5-6',
        mode='edit',
        session_id='chat-claude-1',
        lent_tools=('Lookup',),
        steer=steer,
    )

    async def drive_gates(proc: ReplayProcess) -> None:
        await proc.wait_gate('mid_turn_steer')
        steer.push('Use verbose output.')
        proc.release_gate('mid_turn_steer')

    result = await driver.run_turn(
        [{'role': 'user', 'content': 'Run the tests.'}],
        on_gates=drive_gates,
        expected_session='claude-sess-01',
        rpc=False,
    )

    # Final answer and streaming deltas
    assert 'All 12 tests passed with verbose output.' in (result.final.llm_response or '')
    assert 'Inspecting test suite... running pytest.' in (result.final.thinking or '')
    assert result.final.finish_reason == 'stop'

    # Mid-turn steer confirmed via replay_user_messages steer_ack
    assert steer.read == ['Use verbose output.']
    assert steer.refused == []

    # Bash tool card reached terminal 'done'; lent mcp__cognitrix__Lookup never appeared
    terminals = _card_terminal_states(result.checker.cards)
    assert len(terminals) == 1
    bash_card = next(iter(terminals.values()))
    assert bash_card['raw_name'] == 'Bash'
    assert bash_card['status'] == 'done'
    assert '12 passed' in str(bash_card.get('result') or '')
    assert all('Lookup' not in str(c.get('raw_name') or '') for c in result.checker.cards)

    # Usage includes cache read + cache creation inside prompt_tokens
    assert result.final.usage == {
        'prompt_tokens': 220,
        'completion_tokens': 45,
        'cached_tokens': 80,
        'cache_write_tokens': 20,
    }

    # rate_limit_event recorded to harness_limits.json
    limits_file = workdir / 'harness_limits.json'
    assert limits_file.exists()
    limits_data = _read_json(limits_file)
    claude_windows = limits_data['claude-code']['windows']
    assert claude_windows['five_hour']['used'] == 35.0
    assert limits_data['claude-code']['source'] == 'stream'

    # Session persisted with users count incremented for the steered message (1 + 1 = 2)
    sessions = _read_json(workdir / 'harness_sessions.json')
    assert sessions['chat-claude-1']['session'] == 'claude-sess-01'
    assert sessions['chat-claude-1']['users'] == 2
    assert sessions['chat-claude-1']['transport'] == 'oneshot'


# ---------------------------------------------------------------------------
# 2. Codex app-server contract (approve, deny, reasoning timing, steer, limits)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_app_server_full_contract(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex app-server: initialize -> thread/start -> turn/start, reasoning timing,
    commandExecution + fileChange approvals, external vs lent mcpToolCall,
    rateLimits, mid-turn turn/steer via gate, tokenUsage, and turn/completed."""
    steps = load_steps('codex_app_server')
    steer = StubSteer()

    # Deterministic monotonic clock scoped ONLY to harness_rpc (never freeze asyncio's global time.monotonic)
    fake_clock = {'t': 1000.0}

    class _FakeTime:
        @staticmethod
        def monotonic() -> float:
            return fake_clock['t']

    monkeypatch.setattr(rpc, 'time', _FakeTime)

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider='codex',
        steps=steps,
        model='gpt-6.2-sol',
        mode='ask',
        session_id='chat-codex-1',
        lent_tools=('Lookup',),
        approve_answers={'Bash': True, 'Write': True},
        steer=steer,
        require_jsonrpc=False,  # Codex app-server wire format omits "jsonrpc"
    )

    async def drive_gates(proc: ReplayProcess) -> None:
        await proc.wait_gate('reasoning_tick')
        fake_clock['t'] += 1.75
        proc.release_gate('reasoning_tick')

        await proc.wait_gate('mid_turn_steer')
        steer.push('Focus on edge cases.')
        proc.release_gate('mid_turn_steer')

    result = await driver.run_turn(
        [{'role': 'user', 'content': 'Update app.py and check PR 42.'}],
        on_gates=drive_gates,
        expected_session='codex-thr-1',
        rpc=True,
    )

    # Approvals were routed to Cognitrix approver with exact tool names & inputs
    assert result.asked == [
        ('Bash', {'command': 'pytest -q'}),
        ('Write', {'file_path': 'app.py'}),
    ]

    # Deterministic reasoning summary duration recorded from item/started -> item/completed
    assert len(result.checker.reasoning_done_events) == 1
    assert result.checker.reasoning_done_events[0]['reasoning_done_ms'] == 1750
    assert 'Checked workspace and planned command.' in (result.final.thinking or '')

    # Tool cards: commandExecution, fileChange, github/get_pr shown; lent cognitrix/Lookup hidden
    terminals = _card_terminal_states(result.checker.cards)
    raw_names = {c['raw_name'] for c in terminals.values()}
    assert raw_names == {'command_execution', 'file_change', 'get_pr'}
    assert all(c['status'] == 'done' for c in terminals.values())
    assert all(c.get('raw_name') != 'Lookup' for c in result.checker.cards)

    # Mid-turn steer delivered via turn/steer and confirmed
    assert steer.read == ['Focus on edge cases.']
    assert steer.refused == []

    # Final text and token usage
    assert 'Updated app.py and addressed edge cases.' in (result.final.llm_response or '')
    assert result.final.usage == {
        'prompt_tokens': 240,
        'completion_tokens': 65,
        'cached_tokens': 40,
    }

    # account/rateLimits/updated persisted to harness_limits.json
    limits_data = _read_json(workdir / 'harness_limits.json')
    assert limits_data['codex']['windows']['primary']['used'] == 22.5
    assert limits_data['codex']['windows']['secondary']['used'] == 14.0

    # Session persisted under rpc key
    sessions = _read_json(workdir / 'harness_sessions.json')
    assert sessions['chat-codex-1|rpc']['session'] == 'codex-thr-1'
    assert sessions['chat-codex-1|rpc']['transport'] == 'rpc'


@pytest.mark.asyncio
async def test_codex_app_server_denial_contract(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex app-server: commandExecution and fileChange denial replies send
    ``{"decision": "decline"}`` and failed items surface as terminal ``error`` cards."""
    steps = [
        TranscriptStep('out', {'method': 'initialize'}, reply={'result': {'userAgent': 'codex/1.0'}}),
        TranscriptStep('out', {'method': 'initialized'}),
        TranscriptStep('out', {'method': 'thread/start'}, reply={'result': {'thread': {'id': 'codex-deny-1'}}}),
        TranscriptStep('out', {'method': 'turn/start'}, reply={'result': {'turn': {'id': 'turn-deny-1', 'status': 'inProgress'}}}),
        TranscriptStep('in', {
            'method': 'item/started',
            'params': {'item': {'id': 'cmd-deny', 'type': 'commandExecution', 'command': 'rm -rf build'}},
        }),
        TranscriptStep('in', {
            'id': 600,
            'method': 'item/commandExecution/requestApproval',
            'params': {'itemId': 'cmd-deny', 'command': 'rm -rf build'},
        }),
        TranscriptStep('out', {'id': 600, 'result': {'decision': 'decline'}}),
        TranscriptStep('in', {
            'method': 'item/completed',
            'params': {'item': {
                'id': 'cmd-deny', 'type': 'commandExecution', 'command': 'rm -rf build',
                'status': 'declined', 'exitCode': 1, 'aggregatedOutput': 'User declined command',
            }},
        }),
        TranscriptStep('in', {
            'method': 'item/started',
            'params': {'item': {
                'id': 'fc-deny', 'type': 'fileChange',
                'changes': [{'path': 'secret.env', 'kind': 'update', 'diff': ''}],
            }},
        }),
        TranscriptStep('in', {
            'id': 601,
            'method': 'item/fileChange/requestApproval',
            'params': {'itemId': 'fc-deny'},
        }),
        TranscriptStep('out', {'id': 601, 'result': {'decision': 'decline'}}),
        TranscriptStep('in', {
            'method': 'item/completed',
            'params': {'item': {
                'id': 'fc-deny', 'type': 'fileChange',
                'changes': [{'path': 'secret.env', 'kind': 'update'}],
                'status': 'declined',
            }},
        }),
        TranscriptStep('in', {
            'method': 'item/completed',
            'params': {'item': {'id': 'm-1', 'type': 'agentMessage', 'text': 'Skipped both blocked actions.'}},
        }),
        TranscriptStep('in', {
            'method': 'turn/completed',
            'params': {'threadId': 'codex-deny-1', 'turn': {'id': 'turn-deny-1', 'status': 'completed'}},
        }),
    ]

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider='codex',
        steps=steps,
        mode='ask',
        session_id='chat-codex-deny',
        approve_answers={'Bash': (False, 'Blocked destructive command'), 'Write': (False, 'Protected file')},
        require_jsonrpc=False,
    )

    result = await driver.run_turn(expected_session='codex-deny-1', rpc=True)

    assert result.asked == [
        ('Bash', {'command': 'rm -rf build'}),
        ('Write', {'file_path': 'secret.env'}),
    ]
    terminals = _card_terminal_states(result.checker.cards)
    assert len(terminals) == 2
    assert all(card['status'] == 'error' for card in terminals.values())
    assert 'Skipped both blocked actions.' in (result.final.llm_response or '')


# ---------------------------------------------------------------------------
# 3. Antigravity ACP v1 contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_antigravity_acp_v1_contract(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Antigravity ACP v1: initialize -> session/new -> session/set_config_option,
    agent_thought_chunk, call_mcp_tool lent-bridge auto-approval (no double card),
    non-lent permission prompt, usage_update, agent_message_chunk, and completion."""
    steps = load_steps('acp_v1_antigravity')

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider='antigravity-cli',
        steps=steps,
        model='gemini-3.8-flash-medium',
        mode='ask',
        session_id='chat-agy-1',
        lent_tools=('Lookup',),
        approve_answers={'Bash': True},
        require_jsonrpc=True,
    )

    result = await driver.run_turn(
        [{'role': 'user', 'content': 'Check git status and load the roadmap.'}],
        expected_session='agy-sess-01',
        rpc=True,
    )

    # Lent call_mcp_tool(ServerName="cognitrix", ToolName="Lookup") bypassed user approver;
    # only the non-lent Bash command reached approve()
    assert result.asked == [('Bash', {'command': 'git status'})]

    # Lent call_mcp_tool produced zero raw CLI tool cards; git status card completed cleanly
    terminals = _card_terminal_states(result.checker.cards)
    assert len(terminals) == 1
    cmd_card = next(iter(terminals.values()))
    assert cmd_card['raw_name'] == 'Bash'
    assert cmd_card['status'] == 'done'
    assert 'On branch main' in str(cmd_card.get('result') or '')

    # Reasoning, final text, and ACP usage mapping (input+cachedRead, output+thought)
    assert 'Checking repository status' in (result.final.thinking or '')
    assert result.final.llm_response == 'Repository is clean and roadmap loaded.'
    assert result.final.usage == {
        'prompt_tokens': 210,
        'completion_tokens': 60,
        'cached_tokens': 60,
        'cache_write_tokens': 0,
    }


# ---------------------------------------------------------------------------
# 4. Copilot & OpenCode ACP v1 contracts (replay muting, cancel-steer, recovery)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['copilot-cli', 'opencode'])
async def test_acp_v1_session_load_muting_and_cancel_steer(
    provider: str, workdir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copilot & OpenCode ACP v1: session/load mutes replayed history updates,
    mid-turn steering sends session/cancel via replay gate, closes in-flight tool
    calls cleanly as error, and continues with a follow-up session/prompt."""
    chat_id = f'chat-{provider}-steer'
    # Pre-seed an existing RPC session so harness.stream() resumes via session/load
    h.remember(
        chat_id,
        provider,
        '',
        str(workdir),
        'acp-prev-1',
        users=1,
        prompt=h.prompt_digest(''),
        rpc=True,
    )

    steps = load_steps('acp_v1_copilot_opencode')
    steer = StubSteer()

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider=provider,
        steps=steps,
        model='',
        mode='ask',
        session_id=chat_id,
        lent_tools=('Lookup',),
        steer=steer,
        require_jsonrpc=True,
    )

    async def drive_gates(proc: ReplayProcess) -> None:
        await proc.wait_gate('acp_mid_turn_steer')
        steer.push('Also check lint.')
        proc.release_gate('acp_mid_turn_steer')

    messages = [
        {'role': 'user', 'content': 'Previous turn.'},
        {'role': 'assistant', 'content': 'Previous reply.'},
        {'role': 'user', 'content': 'Run the build.'},
    ]
    result = await driver.run_turn(
        messages,
        on_gates=drive_gates,
        expected_session='acp-prev-1',
        rpc=True,
    )

    # History updates emitted during session/load were strictly muted
    combined_chunks = ''.join(result.checker.chunks)
    assert 'MUTED_HISTORY_MESSAGE' not in combined_chunks
    assert 'MUTED_HISTORY_MESSAGE' not in (result.final.llm_response or '')
    assert all('old_cmd' not in str(c.get('params') or '') for c in result.checker.cards)

    # Steer was confirmed and both prompt parts completed cleanly
    assert steer.read == ['Also check lint.']
    assert 'Build finished.' in (result.final.llm_response or '')
    assert 'Lint is clean.' in (result.final.llm_response or '')

    # tc-build completed as done; tc-cut (interrupted by cancel) closed cleanly as error
    terminals = _card_terminal_states(result.checker.cards)
    by_cmd = {str((c.get('params') or {}).get('command') or ''): c for c in terminals.values()}
    assert by_cmd['make build']['status'] == 'done'
    assert by_cmd['make test']['status'] == 'error'
    assert 'Stopped before it finished.' in str(by_cmd['make test'].get('result') or '')

    # Per-prompt usage accumulated across both session/prompt calls
    assert result.final.usage == {
        'prompt_tokens': 125,  # (30 + 50 + 5) + 40
        'completion_tokens': 29,  # (10 + 4) + 15
        'cached_tokens': 50,
        'cache_write_tokens': 5,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['copilot-cli', 'opencode'])
async def test_acp_v1_empty_abort_recovery_prompt(
    provider: str, workdir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copilot & OpenCode ACP v1: when a permission denial leaves the first prompt
    with zero text, AcpTurn automatically issues one recovery prompt so the model
    can explain what blocked it and complete cleanly."""
    steps = [
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'initialize', 'params': {'protocolVersion': '$any'}},
            reply={'result': {'protocolVersion': 1, 'agentCapabilities': {'mcpCapabilities': {'http': True}}}},
        ),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'session/new'},
            reply={'result': {'sessionId': 'acp-rec-1'}},
        ),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'session/prompt', 'params': {'sessionId': 'acp-rec-1'}},
        ),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'method': 'session/update',
            'params': {'sessionId': 'acp-rec-1', 'update': {
                'sessionUpdate': 'tool_call', 'toolCallId': 'tc-deny-1',
                'title': 'rm -rf /tmp/x', 'kind': 'execute', 'status': 'pending',
                'rawInput': {'command': 'rm -rf /tmp/x'},
            }},
        }),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'id': 700, 'method': 'session/request_permission',
            'params': {
                'sessionId': 'acp-rec-1',
                'toolCall': {
                    'toolCallId': 'tc-deny-1', 'title': 'rm -rf /tmp/x',
                    'kind': 'execute', 'rawInput': {'command': 'rm -rf /tmp/x'},
                },
                'options': [
                    {'optionId': 'once', 'name': 'Allow', 'kind': 'allow_once'},
                    {'optionId': 'no', 'name': 'Reject', 'kind': 'reject_once'},
                ],
            },
        }),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'id': 700, 'result': {'outcome': {'outcome': 'selected', 'optionId': 'no'}}},
        ),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'method': 'session/update',
            'params': {'sessionId': 'acp-rec-1', 'update': {
                'sessionUpdate': 'tool_call_update', 'toolCallId': 'tc-deny-1', 'status': 'failed',
            }},
        }),
        # First prompt ends with no text after denial -> triggers automatic recovery prompt
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'id': '$reply:session/prompt',
            'result': {'stopReason': 'cancelled', 'usage': {'inputTokens': 20, 'outputTokens': 0}},
        }),
        TranscriptStep(
            'out',
            {
                'jsonrpc': '2.0',
                'method': 'session/prompt',
                'params': {
                    'sessionId': 'acp-rec-1',
                    'prompt': [{'type': 'text', 'text': '$contains:your previous step ended without a reply'}],
                },
            },
        ),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'method': 'session/update',
            'params': {'sessionId': 'acp-rec-1', 'update': {
                'sessionUpdate': 'agent_message_chunk',
                'content': {'type': 'text', 'text': 'Command was denied; no files were removed.'},
            }},
        }),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'id': '$reply:session/prompt',
            'result': {'stopReason': 'end_turn', 'usage': {'inputTokens': 25, 'outputTokens': 12}},
        }),
    ]

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider=provider,
        steps=steps,
        mode='ask',
        session_id=f'chat-{provider}-recovery',
        approve_answers={'Bash': (False, 'Policy forbids rm -rf')},
        require_jsonrpc=True,
    )

    result = await driver.run_turn(expected_session='acp-rec-1', rpc=True)

    assert result.final.llm_response == 'Command was denied; no files were removed.'
    terminals = _card_terminal_states(result.checker.cards)
    assert len(terminals) == 1
    card = next(iter(terminals.values()))
    assert card['status'] == 'error'
    assert 'Policy forbids rm -rf' in str(card.get('result') or '')


@pytest.mark.asyncio
async def test_acp_v1_double_empty_abort_surfaces_error(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When even the automatic ACP recovery prompt yields no text, the turn fails
    cleanly with a non-empty error (verified by StreamInvariantChecker)."""
    steps = [
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'initialize'},
            reply={'result': {'protocolVersion': 1, 'agentCapabilities': {}}},
        ),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'session/new'},
            reply={'result': {'sessionId': 'acp-empty-fail'}},
        ),
        TranscriptStep('out', {'jsonrpc': '2.0', 'method': 'session/prompt'}),
        TranscriptStep('in', {'jsonrpc': '2.0', 'id': '$reply:session/prompt', 'result': {'stopReason': 'cancelled'}}),
        TranscriptStep(
            'out',
            {
                'jsonrpc': '2.0',
                'method': 'session/prompt',
                'params': {'prompt': [{'type': 'text', 'text': '$contains:your previous step ended without a reply'}]},
            },
        ),
        TranscriptStep('in', {'jsonrpc': '2.0', 'id': '$reply:session/prompt', 'result': {'stopReason': 'cancelled'}}),
    ]

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider='opencode',
        steps=steps,
        mode='ask',
        session_id='chat-opencode-empty-fail',
        require_jsonrpc=True,
    )

    result = await driver.run_turn(expect_success=False, rpc=True)
    assert result.final.error
    assert 'ended without a reply' in result.final.error


# ---------------------------------------------------------------------------
# 5. StreamInvariantChecker & ReplayProcess negative / failure tests
# ---------------------------------------------------------------------------


def test_invariant_checker_catches_unclosed_and_stray_think_tags() -> None:
    """Prove StreamInvariantChecker catches unclosed <think>, nested <think>, and stray </think>."""
    # Unclosed <think>
    unclosed = StreamInvariantChecker()
    r1 = LLMResponse(finish_reason='stop')
    r1.current_chunk = '<think>still thinking without closing'
    unclosed.on_response(r1)
    with pytest.raises(InvariantViolationError) as exc_info:
        unclosed.finalize(expect_success=True)
    assert any('Unclosed <think>' in v for v in exc_info.value.violations)

    # Stray </think> and nested <think>
    bad_tags = StreamInvariantChecker()
    r_stray = LLMResponse()
    r_stray.current_chunk = 'oops </think>'
    bad_tags.on_response(r_stray)

    r_nested = LLMResponse(finish_reason='stop')
    r_nested.current_chunk = '<think>outer<think>inner</think></think>'
    bad_tags.on_response(r_nested)

    violations = bad_tags.finalize(expect_success=True, raise_on_error=False)
    assert any('Stray </think>' in v for v in violations)
    assert any('Nested <think>' in v for v in violations)


def test_invariant_checker_catches_orphaned_running_tool_card() -> None:
    """Prove StreamInvariantChecker catches tool cards that never reach done/error."""
    checker = StreamInvariantChecker()
    checker.on_tool_card({
        'id': 'cli_1_tu1',
        'name': 'Run command',
        'raw_name': 'Bash',
        'server': '',
        'params': {'command': 'pytest'},
        'status': 'started',
        'result': '',
    })
    done = LLMResponse(llm_response='Finished', finish_reason='stop')
    done.current_chunk = 'Finished'
    checker.on_response(done)

    with pytest.raises(InvariantViolationError) as exc_info:
        checker.finalize(expect_success=True)
    assert any('Orphaned non-terminal tool card' in v for v in exc_info.value.violations)


def test_invariant_checker_catches_lent_tool_duplication() -> None:
    """Prove StreamInvariantChecker catches lent Cognitrix tools leaking as CLI cards
    (both standard MCP naming and Antigravity's call_mcp_tool wrapper)."""
    checker = StreamInvariantChecker(lent_tools=('Lookup', 'Search_Knowledge'))
    checker.on_tool_card({
        'id': 'cli_1_lent1',
        'name': 'Lookup',
        'raw_name': 'mcp__cognitrix__Lookup',
        'server': 'cognitrix',
        'params': {'q': 'test'},
        'status': 'done',
        'result': 'ok',
    })
    checker.on_tool_card({
        'id': 'cli_1_lent2',
        'name': 'call_mcp_tool',
        'raw_name': 'call_mcp_tool',
        'server': '',
        'params': {'ServerName': 'cognitrix', 'ToolName': 'Search_Knowledge', 'Arguments': {}},
        'status': 'done',
        'result': 'ok',
    })
    done = LLMResponse(llm_response='ok', finish_reason='stop')
    done.current_chunk = 'ok'
    checker.on_response(done)

    violations = checker.finalize(expect_success=True, raise_on_error=False)
    lent_violations = [v for v in violations if 'Lent Cognitrix tool duplicated' in v]
    assert len(lent_violations) == 2


def test_invariant_checker_catches_non_monotonic_usage_and_missing_session(workdir: Path) -> None:
    """Prove StreamInvariantChecker catches negative/regressing usage, missing finish_reason,
    and missing session persistence in harness_sessions.json."""
    checker = StreamInvariantChecker()
    r1 = LLMResponse(usage={'prompt_tokens': 100, 'completion_tokens': 20})
    r1.current_chunk = 'part 1 '
    checker.on_response(r1)

    r2 = LLMResponse(usage={'prompt_tokens': 80, 'completion_tokens': -5}, finish_reason='stop')
    r2.current_chunk = 'part 2'
    checker.on_response(r2)

    violations = checker.finalize(
        expect_success=True,
        chat_id='missing-chat',
        rpc=False,
        store_path=workdir / 'harness_sessions.json',
        raise_on_error=False,
    )
    assert any('regressed monotonically' in v for v in violations)
    assert any('is negative' in v for v in violations)
    assert any('Session store file not persisted' in v for v in violations)


@pytest.mark.asyncio
async def test_replay_process_catches_outgoing_wire_mismatch() -> None:
    """Prove ReplayProcess.assert_complete() fails when outgoing stdin frames violate
    the expected wire transcript or leave steps unconsumed."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    steps = [
        TranscriptStep('out', {'jsonrpc': '2.0', 'method': 'initialize', 'params': {'protocolVersion': 1}}),
        TranscriptStep('in', {'jsonrpc': '2.0', 'id': 1, 'result': {}}),
    ]
    proc = ReplayProcess(steps, loop=loop, stdout_queue=q, require_jsonrpc=True).start()
    proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'wrong/method', 'params': {}}).encode() + b'\n')

    with pytest.raises(AssertionError, match='Wire-replay contract mismatch'):
        proc.assert_complete()


@pytest.mark.asyncio
async def test_replay_process_catches_unexpected_trailing_outgoing_frames() -> None:
    """Prove ReplayProcess.assert_complete() fails when unexpected trailing outgoing
    frames remain on stdin after all transcript steps are consumed."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    steps = [
        TranscriptStep('out', {'jsonrpc': '2.0', 'method': 'initialize'}, reply={'result': {'protocolVersion': 1}}),
    ]
    proc = ReplayProcess(steps, loop=loop, stdout_queue=q, require_jsonrpc=True).start()
    proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}).encode() + b'\n')
    proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'unexpected/trailing', 'params': {}}).encode() + b'\n')

    with pytest.raises(AssertionError, match='unexpected trailing outgoing frame'):
        proc.assert_complete()


# ---------------------------------------------------------------------------
# 6. ACP v2 fixture structural & real end-to-end wire-replay contract
# ---------------------------------------------------------------------------


def test_acp_v2_fixture_structural_contract() -> None:
    """Validate acp_v2_sample.ndjson matches production McpOverAcpBridge and ACP v2
    wire envelopes (no fabricated 'connected' or 'message' keys)."""
    records = load_fixture('acp_v2_sample')
    steps = load_steps('acp_v2_sample')
    assert len(records) == len(steps) >= 10

    by_label = {step.label: step for step in steps}

    # 1. info-shaped initialize with protocolVersion == 2 and v2 capability flags
    init_step = by_label['initialize_v2']
    assert init_step.direction == 'out'
    assert isinstance(init_step.payload, dict)
    assert init_step.payload['params']['protocolVersion'] == 2
    assert isinstance(init_step.reply, dict)
    init_result = init_step.reply['result']
    assert init_result['protocolVersion'] == 2
    assert {'name', 'title', 'version'} <= set(init_result['info'])
    assert init_result['capabilities']['mcp']['overAcp'] is True
    assert init_result['capabilities']['elicitation']['form'] is True

    # 2. MCP-over-ACP lifecycle matches McpOverAcpBridge production wire schemas:
    #    - mcp/connect returns {"connectionId": "mcp-<16 hex>"} (no "connected")
    #    - mcp/message takes captured $ref:conn_id and returns {"response": {...}} (not "message")
    #    - mcp/disconnect takes captured $ref:conn_id and returns {}
    connect_req = by_label['mcp_connect_req']
    connect_resp = by_label['mcp_connect_resp']
    assert connect_req.direction == 'in' and connect_resp.direction == 'out'
    assert isinstance(connect_req.payload, dict) and isinstance(connect_resp.payload, dict)
    assert connect_req.payload['method'] == 'mcp/connect'
    assert connect_req.payload['id'] == connect_resp.payload['id']
    assert 'connected' not in connect_resp.payload['result']
    assert str(connect_resp.payload['result']['connectionId']).startswith('$capture:conn_id:')

    msg_req = by_label['mcp_message_req']
    msg_resp = by_label['mcp_message_resp']
    assert msg_req.direction == 'in' and msg_resp.direction == 'out'
    assert isinstance(msg_req.payload, dict) and isinstance(msg_resp.payload, dict)
    assert msg_req.payload['method'] == 'mcp/message'
    assert msg_req.payload['id'] == msg_resp.payload['id']
    assert msg_req.payload['params']['connectionId'] == '$ref:conn_id'
    assert 'response' in msg_resp.payload['result']
    assert 'message' not in msg_resp.payload['result']

    disc_req = by_label['mcp_disconnect_req']
    disc_resp = by_label['mcp_disconnect_resp']
    assert disc_req.direction == 'in' and disc_resp.direction == 'out'
    assert isinstance(disc_req.payload, dict) and isinstance(disc_resp.payload, dict)
    assert disc_req.payload['method'] == 'mcp/disconnect'
    assert disc_req.payload['id'] == disc_resp.payload['id']
    assert disc_req.payload['params']['connectionId'] == '$ref:conn_id'
    assert disc_resp.payload['result'] == {}

    # 3. elicitation/create request + accept response matching requestedSchema
    elicit_req = by_label['elicitation_create_req']
    elicit_resp = by_label['elicitation_create_resp']
    assert elicit_req.direction == 'in' and elicit_resp.direction == 'out'
    assert isinstance(elicit_req.payload, dict) and isinstance(elicit_resp.payload, dict)
    assert elicit_req.payload['method'] == 'elicitation/create'
    assert elicit_req.payload['id'] == elicit_resp.payload['id']
    schema = elicit_req.payload['params']['requestedSchema']
    chosen = elicit_resp.payload['result']['content']['target']
    assert chosen in schema['properties']['target']['enum']

    # 4. Terminal state_update: idle notification with stopReason and usage
    idle = by_label['state_update_idle']
    assert idle.direction == 'in'
    assert isinstance(idle.payload, dict)
    update = idle.payload['params']['update']
    assert update['sessionUpdate'] == 'state_update'
    assert update['state'] == 'idle'
    assert update['stopReason'] == 'end_turn'
    assert update['usage']['inputTokens'] > 0
    assert update['usage']['outputTokens'] > 0


@pytest.mark.asyncio
async def test_acp_v2_fixture_replays_cleanly_over_peer(
    workdir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise acp_v2_sample.ndjson end-to-end through ContractHarness / harness.stream()
    running real AcpTurn, McpOverAcpBridge, AcpTurnStateTracker, handle_acp_elicitation,
    and StreamInvariantChecker (no mocked protocol handlers)."""
    steps = load_steps('acp_v2_sample')

    async def fake_ask(spec: QuestionSpec) -> QuestionAnswer:
        assert len(spec.questions) == 1
        q = spec.questions[0]
        staging_opt = next(opt for opt in q.options if opt.label == 'staging')
        return QuestionAnswer(
            status='answered',
            answer_type='option',
            option_id=staging_opt.id,
            text=staging_opt.label,
        )

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider='copilot-cli',
        steps=steps,
        model='',
        mode='ask',
        session_id='chat-acp-v2-e2e',
        lent_tools=('Lookup',),
        tool_results={'Lookup': 'staging'},
        ask_question=fake_ask,
        require_jsonrpc=True,
    )

    result = await driver.run_turn(
        [{'role': 'user', 'content': 'Deploy to the target environment.'}],
        expected_session='acp2-sess-01',
        rpc=True,
    )

    # Real McpOverAcpBridge allocated a live mcp-<16 hex> connectionId and executed Lookup
    conn_id = result.process.captured_vars.get('conn_id')
    assert isinstance(conn_id, str) and re.fullmatch(r'mcp-[0-9a-f]{16}', conn_id)
    assert result.called_tools == [('Lookup', {'query': 'deploy'})]

    # Verify exact production mcp/connect and mcp/message response envelopes on the wire
    by_id = {frame.get('id'): frame for frame in result.process.recorded_out if 'id' in frame and 'result' in frame}
    assert set(by_id[900]['result'].keys()) == {'connectionId'}
    assert by_id[900]['result']['connectionId'] == conn_id
    assert 'response' in by_id[901]['result']
    assert 'message' not in by_id[901]['result']
    assert by_id[902]['result'] == {}

    # Real handle_acp_elicitation converted requestedSchema -> QuestionSpec -> accept content
    assert result.questions is not None and len(result.questions) == 1
    assert by_id[903]['result'] == {'action': 'accept', 'content': {'target': 'staging'}}

    # Real AcpTurnStateTracker completed on state_update: idle with usage and streaming chunks
    assert 'Connecting to MCP bridge and checking target environment.' in (result.final.thinking or '')
    assert result.final.llm_response == 'Deployed to staging over ACP v2.'
    assert result.final.finish_reason == 'stop'
    assert result.final.usage == {
        'prompt_tokens': 100,  # 90 input + 10 cachedRead
        'completion_tokens': 33,  # 25 output + 8 thought
        'cached_tokens': 10,
        'cache_write_tokens': 0,
    }


@pytest.mark.asyncio
async def test_custom_acp_provider_wire_replay(
    workdir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ContractHarness replays a custom `acp:<id>` provider end-to-end through
    harness.stream(), preserving custom args/env, session persistence, and invariants."""
    acp_registry.save_custom_harness({
        'id': 'my-custom',
        'label': 'My Custom ACP',
        'command': 'my-custom-acp',
        'args': ['acp', '--stdio'],
        'env': {'MY_CUSTOM_FLAG': '1'},
        'models': ['custom-fast'],
    })

    steps = [
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'initialize', 'params': {'protocolVersion': '$any'}},
            reply={'result': {'protocolVersion': 1, 'agentCapabilities': {'mcpCapabilities': {'http': True}}}},
        ),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'session/new', 'params': {'cwd': '$any'}},
            reply={'result': {'sessionId': 'custom-acp-sess-1'}},
        ),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'session/prompt', 'params': {'sessionId': 'custom-acp-sess-1'}},
        ),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'method': 'session/update',
            'params': {'sessionId': 'custom-acp-sess-1', 'update': {
                'sessionUpdate': 'agent_message_chunk',
                'content': {'type': 'text', 'text': 'Hello from custom ACP!'},
            }},
        }),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'id': '$reply:session/prompt',
            'result': {'stopReason': 'end_turn', 'usage': {'inputTokens': 15, 'outputTokens': 6}},
        }),
    ]

    spawn_calls: list[ReplayProcess] = []
    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider='acp:my-custom',
        steps=steps,
        model='',
        mode='ask',
        session_id='chat-custom-acp-1',
        lent_tools=('Lookup',),
        require_jsonrpc=True,
        on_spawn=spawn_calls.append,
    )

    result = await driver.run_turn(
        [{'role': 'user', 'content': 'Say hello.'}],
        expected_session='custom-acp-sess-1',
        rpc=True,
    )

    assert result.final.llm_response == 'Hello from custom ACP!'
    assert result.process.argv[:3] == ['/fake/bin/my-custom-acp', 'acp', '--stdio']
    assert result.process.env_extra.get('MY_CUSTOM_FLAG') == '1'
    assert len(spawn_calls) == 1
    # ContractHarness.run_turn restored original on_spawn callback (no wrapper accumulation)
    assert driver.on_spawn == spawn_calls.append

    sessions = _read_json(workdir / 'harness_sessions.json')
    assert sessions['chat-custom-acp-1|rpc']['harness'] == 'acp:my-custom'
    assert sessions['chat-custom-acp-1|rpc']['session'] == 'custom-acp-sess-1'


@pytest.mark.asyncio
async def test_custom_acp_provider_with_auth_method_wire_replay(
    workdir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Controlled wire-replay proving custom ``acp:<id>`` with nonempty
    ``auth_method`` sends ``initialize`` -> ``authenticate`` (``methodId``) ->
    ``session/new`` -> ``session/prompt`` through ``harness.stream()``."""
    acp_registry.save_custom_harness({
        'id': 'my-auth-acp',
        'label': 'My Auth ACP',
        'command': 'my-auth-acp',
        'args': ['acp', '--stdio'],
        'auth_method': 'token-auth',
    })

    steps = [
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'initialize', 'params': {'protocolVersion': '$any'}},
            reply={'result': {'protocolVersion': 1, 'agentCapabilities': {'mcpCapabilities': {'http': True}}}},
        ),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'authenticate', 'params': {'methodId': 'token-auth'}},
            reply={'result': {'authenticated': True}},
        ),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'session/new', 'params': {'cwd': '$any'}},
            reply={'result': {'sessionId': 'auth-acp-sess-1'}},
        ),
        TranscriptStep(
            'out',
            {'jsonrpc': '2.0', 'method': 'session/prompt', 'params': {'sessionId': 'auth-acp-sess-1'}},
        ),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'method': 'session/update',
            'params': {'sessionId': 'auth-acp-sess-1', 'update': {
                'sessionUpdate': 'agent_message_chunk',
                'content': {'type': 'text', 'text': 'Authenticated custom ACP reply!'},
            }},
        }),
        TranscriptStep('in', {
            'jsonrpc': '2.0', 'id': '$reply:session/prompt',
            'result': {'stopReason': 'end_turn', 'usage': {'inputTokens': 12, 'outputTokens': 5}},
        }),
    ]

    driver = ContractHarness(
        monkeypatch,
        workdir=workdir,
        provider='acp:my-auth-acp',
        steps=steps,
        model='',
        mode='ask',
        session_id='chat-custom-auth-acp-1',
        require_jsonrpc=True,
    )

    result = await driver.run_turn(
        [{'role': 'user', 'content': 'Say hello.'}],
        expected_session='auth-acp-sess-1',
        rpc=True,
    )

    assert result.final.llm_response == 'Authenticated custom ACP reply!'
    sent_methods = [frame.get('method') for frame in result.process.recorded_out if frame.get('method')]
    assert sent_methods == ['initialize', 'authenticate', 'session/new', 'session/prompt']


# ---------------------------------------------------------------------------
# 7. Fixture inventory sanity check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'fixture_name',
    [
        'claude_code_stream',
        'codex_app_server',
        'acp_v1_antigravity',
        'acp_v1_copilot_opencode',
        'acp_v2_sample',
    ],
)
def test_all_recorded_fixtures_parse_as_valid_ndjson(fixture_name: str) -> None:
    """Every recorded fixture in tests/harness_replay/fixtures/ parses cleanly."""
    records = load_fixture(fixture_name)
    steps = load_steps(fixture_name)
    assert len(records) == len(steps) > 0
    assert all(step.direction in ('in', 'out', 'gate') for step in steps)
