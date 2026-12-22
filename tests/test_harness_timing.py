"""Outer timing for coding-agent CLI turns (cognitrix/providers/harness.py):
model_call records in timing.jsonl, response.timing, TTFT, usage tokens,
early failures, and no double-logging via respond()."""
import asyncio
import importlib.util
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

from cognitrix.common import timing_log
from cognitrix.common.folders import WRITE, Folder
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import harness as h
from cognitrix.providers.base import LLM


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    return tmp_path


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    folder = tmp_path / 'timing_logs'
    monkeypatch.setattr(timing_log, 'folder', lambda: folder)
    timing_log.reset()
    yield folder
    timing_log.reset()


def _records(folder: Path) -> list[dict]:
    path = folder / timing_log.FILE_NAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def _install_fake_cli(tmp_path: Path, monkeypatch, key: str, script_body: str) -> Path:
    script = tmp_path / f'fake_{key.replace("-", "_")}.py'
    script.write_text(textwrap.dedent(script_body), encoding='utf-8')
    if os.name == 'nt':
        launcher = tmp_path / f'{key}.cmd'
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding='utf-8')
    else:
        launcher = tmp_path / f'{key}.sh'
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding='utf-8')
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    env_key = f"COGNITRIX_{key.upper().replace('-', '_')}_PATH"
    monkeypatch.setenv(env_key, str(launcher))
    return launcher


async def _run_stream(
    llm: LLM,
    messages: list[dict],
    folder: Folder,
    *,
    chat: str = 'chat-1',
    mode: HostProcessMode = HostProcessMode.TRUSTED_LOCAL,
    read_only: bool = False,
):
    token = h.turn.set(h.TurnInfo(
        session_id=chat, folders=(folder,), host_process_mode=mode, read_only=read_only, chat=chat,
    ))
    try:
        last = None
        async for item in h.stream(llm, messages):
            last = item
        return last
    finally:
        h.turn.reset(token)


async def _run_respond(
    llm: LLM,
    messages: list[dict],
    folder: Folder,
    *,
    chat: str = 'chat-1',
    mode: HostProcessMode = HostProcessMode.TRUSTED_LOCAL,
):
    token = h.turn.set(h.TurnInfo(
        session_id=chat, folders=(folder,), host_process_mode=mode, chat=chat,
    ))
    try:
        return await h.respond(llm, messages)
    finally:
        h.turn.reset(token)


CLAUDE_TIMED = '''\
    import json, os, sys, time
    sys.stdin.readline()
    def out(o):
        print(json.dumps(o), flush=True)
    if os.environ.get('FAIL_SILENT'):
        sys.stderr.write('Authentication failed. Please run /login\\n')
        sys.exit(1)
    out({'type': 'system', 'subtype': 'init', 'session_id': 'sess-t1', 'model': 'claude-sonnet-5-5'})
    time.sleep(0.03)
    out({'type': 'stream_event', 'event': {'type': 'content_block_delta',
         'delta': {'type': 'thinking_delta', 'thinking': 'Planning...'}}})
    time.sleep(0.03)
    out({'type': 'stream_event', 'event': {'type': 'content_block_delta',
         'delta': {'type': 'text_delta', 'text': 'Hello'}}})
    time.sleep(0.03)
    out({'type': 'stream_event', 'event': {'type': 'content_block_delta',
         'delta': {'type': 'text_delta', 'text': ' world'}}})
    out({'type': 'result', 'subtype': 'success', 'session_id': 'sess-t1', 'result': 'Hello world',
         'usage': {
             'input_tokens': 100,
             'cache_read_input_tokens': 400,
             'cache_creation_input_tokens': 50,
             'output_tokens': 25,
         }})
'''


def test_claude_stream_records_timing_ttft_and_tokens(workdir, log_dir, tmp_path, monkeypatch):
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', CLAUDE_TIMED)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet')
    last = asyncio.run(_run_stream(llm, [{'role': 'user', 'content': 'Say hi'}], folder))

    assert last.error is None
    assert last.llm_response == 'Hello world'
    assert last.timing is not None
    assert set(last.timing) >= {'open_ms', 'first_event_ms', 'ttft_ms', 'stream_ms'}
    assert (0 <= last.timing['open_ms'] <= last.timing['first_event_ms']
            <= last.timing['ttft_ms'] <= last.timing['stream_ms'])
    # Init + thinking came well before the first visible text delta.
    assert last.timing['ttft_ms'] - last.timing['first_event_ms'] >= 40
    assert last.timing['stream_ms'] - last.timing['ttft_ms'] >= 20

    [record] = _records(log_dir)
    assert record['kind'] == 'model_call'
    assert record['provider'] == 'claude-code'
    assert record['model'] == 'claude-sonnet-5-5'
    assert record['session'] == 'chat-1'
    assert record['error'] is False
    assert record['cli'] is True
    assert record['whole_message'] is False
    assert 'whole_message' not in last.timing
    for key in ('open_ms', 'first_event_ms', 'ttft_ms', 'stream_ms'):
        assert record[key] == last.timing[key]
    assert record['prompt_tokens'] == 550
    assert record['completion_tokens'] == 25
    assert record['cached_tokens'] == 400
    assert record['cache_write_tokens'] == 50


CODEX_TIMED = '''\
    import json, sys, time
    sys.stdin.read()
    def out(o):
        print(json.dumps(o), flush=True)
    out({'type': 'thread.started', 'thread_id': 'th-1'})
    # Progress note before a tool call: demoted to reasoning, so not TTFT.
    out({'type': 'item.completed', 'item': {'id': 'm0', 'type': 'agent_message', 'text': 'Checking...'}})
    out({'type': 'item.started', 'item': {'id': 'c1', 'type': 'command_execution', 'command': 'ls'}})
    out({'type': 'item.completed', 'item': {'id': 'c1', 'type': 'command_execution', 'command': 'ls',
                                            'aggregated_output': 'a.py', 'exit_code': 0, 'status': 'completed'}})
    time.sleep(0.03)
    out({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'Final answer.'}})
    out({'type': 'turn.completed', 'usage': {
        'input_tokens': 200, 'cached_input_tokens': 50, 'output_tokens': 30,
    }})
    time.sleep(0.03)
'''


def test_codex_whole_message_records_ttft_on_final_answer_and_tokens(workdir, log_dir, tmp_path, monkeypatch):
    _install_fake_cli(tmp_path, monkeypatch, 'codex', CODEX_TIMED)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='codex', model='gpt-6.2-sol')
    last = asyncio.run(_run_stream(llm, [{'role': 'user', 'content': 'Check files'}], folder))

    assert last.error is None
    assert last.llm_response == 'Final answer.'
    assert last.timing is not None
    assert (0 <= last.timing['open_ms'] <= last.timing['first_event_ms']
            <= last.timing['ttft_ms'] <= last.timing['stream_ms'])
    assert last.timing['ttft_ms'] - last.timing['first_event_ms'] >= 20
    assert last.timing['stream_ms'] - last.timing['ttft_ms'] >= 20

    [record] = _records(log_dir)
    assert record['provider'] == 'codex'
    assert record['model'] == 'gpt-6.2-sol'
    assert record['error'] is False
    assert record['cli'] is True
    assert record['whole_message'] is True
    assert last.timing['whole_message'] is True
    assert record['prompt_tokens'] == 200
    assert record['completion_tokens'] == 30
    assert record['cached_tokens'] == 50


OTHER_CLI_SCRIPTS = {
    'copilot-cli': '''\
        import json, sys, time
        sys.stdin.read()
        def out(o):
            print(json.dumps(o), flush=True)
        out({'type': 'session.start', 'data': {'sessionId': 'cop-1'}})
        time.sleep(0.02)
        out({'type': 'assistant.message_delta', 'data': {'deltaContent': 'Copilot reply'}})
        out({'type': 'assistant.usage', 'data': {
            'model': 'gpt-6.2-sol', 'inputTokens': 120, 'outputTokens': 15, 'cacheReadTokens': 20,
        }})
    ''',
    'opencode': '''\
        import json, sys, time
        sys.stdin.read()
        def out(o):
            print(json.dumps(o), flush=True)
        out({'type': 'reasoning', 'sessionID': 'oc-1', 'part': {'text': 'thinking'}})
        time.sleep(0.02)
        out({'type': 'text', 'sessionID': 'oc-1', 'part': {'text': 'OpenCode reply'}})
        out({'type': 'step_finish', 'sessionID': 'oc-1', 'part': {'tokens': {
            'input': 60, 'output': 12, 'reasoning': 3, 'cache': {'read': 40, 'write': 0},
        }}})
    ''',
    'antigravity-cli': '''\
        import json, sys, time
        sys.stdin.readline()
        def out(o):
            print(json.dumps(o), flush=True)
        out({'event': 'step_update', 'step_update': {'step_type': 'tool', 'state': 'DONE',
             'step_id': 's1', 'tool_info': {'name': 'Read', 'parameters': {'path': 'a.py'}, 'result': 'ok'}}})
        time.sleep(0.02)
        out({'event': 'result', 'result': {
            'conversation_id': 'agy-1',
            'status': 'SUCCESS',
            'response': 'Antigravity reply',
            'usage': {'input_tokens': 300, 'output_tokens': 40, 'cache_read_tokens': 100},
        }})
    ''',
}


@pytest.mark.parametrize(
    ('provider', 'model', 'expected_model', 'expected_tokens', 'expected_whole'),
    [
        ('copilot-cli', 'auto', 'gpt-6.2-sol', (120, 15, 20), False),
        ('opencode', 'openai/gpt-6.2-sol', 'openai/gpt-6.2-sol', (100, 15, 40), True),
        ('antigravity-cli', 'gemini-3.8-flash-medium', 'gemini-3.8-flash-medium', (300, 40, 100), True),
    ],
)
def test_other_cli_harnesses_emit_model_call_records(
    workdir, log_dir, tmp_path, monkeypatch, provider, model, expected_model, expected_tokens, expected_whole,
):
    _install_fake_cli(tmp_path, monkeypatch, provider, OTHER_CLI_SCRIPTS[provider])
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider=provider, model=model)
    last = asyncio.run(_run_stream(llm, [{'role': 'user', 'content': 'Hi'}], folder))

    assert last.error is None
    assert last.timing is not None
    assert (0 <= last.timing['open_ms'] <= last.timing['first_event_ms']
            <= last.timing['ttft_ms'] <= last.timing['stream_ms'])
    [record] = _records(log_dir)
    assert record['kind'] == 'model_call'
    assert record['provider'] == provider
    assert record['model'] == expected_model
    assert record['error'] is False
    assert record['cli'] is True
    assert record['whole_message'] is expected_whole
    assert bool(last.timing.get('whole_message')) is expected_whole
    assert (record['prompt_tokens'], record['completion_tokens'], record['cached_tokens']) == expected_tokens


def test_early_failures_record_error_without_open_or_ttft(workdir, log_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(h, 'find_program', lambda key: None)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet')
    last = asyncio.run(_run_stream(llm, [{'role': 'user', 'content': 'Hi'}], folder))

    assert last.error and 'not installed' in last.error
    assert last.timing is not None
    assert last.timing['open_ms'] is None
    assert last.timing['first_event_ms'] is None
    assert last.timing['ttft_ms'] is None
    assert last.timing['stream_ms'] >= 0

    [record] = _records(log_dir)
    assert record['kind'] == 'model_call'
    assert record['provider'] == 'claude-code'
    assert record['model'] == 'sonnet'
    assert record['error'] is True
    assert record['open_ms'] is None
    assert record['first_event_ms'] is None
    assert record['ttft_ms'] is None
    assert record['prompt_tokens'] is None
    assert record['completion_tokens'] is None


def test_process_crash_before_any_event_records_open_but_not_first_event_or_ttft(
    workdir, log_dir, tmp_path, monkeypatch,
):
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', CLAUDE_TIMED)
    monkeypatch.setenv('FAIL_SILENT', '1')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet')
    last = asyncio.run(_run_stream(llm, [{'role': 'user', 'content': 'Hi'}], folder))

    assert last.error
    assert last.timing['open_ms'] is not None
    assert last.timing['first_event_ms'] is None
    assert last.timing['ttft_ms'] is None
    assert last.timing['stream_ms'] >= last.timing['open_ms']

    [record] = _records(log_dir)
    assert record['error'] is True
    assert record['open_ms'] == last.timing['open_ms']
    assert record['first_event_ms'] is None
    assert record['ttft_ms'] is None


def test_respond_does_not_double_log(workdir, log_dir, tmp_path, monkeypatch):
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', CLAUDE_TIMED)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet')
    out = asyncio.run(_run_respond(llm, [{'role': 'user', 'content': 'Say hi'}], folder))

    assert out.error is None
    assert out.llm_response == 'Hello world'
    assert out.current_chunk == ''
    assert out.timing is not None
    assert out.timing['ttft_ms'] is not None
    records = _records(log_dir)
    assert len(records) == 1
    assert records[0]['provider'] == 'claude-code'
    assert records[0]['completion_tokens'] == 25


def test_cli_timing_record_feeds_timing_report_tok_s(workdir, log_dir, tmp_path, monkeypatch):
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', CLAUDE_TIMED)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet')
    asyncio.run(_run_respond(llm, [{'role': 'user', 'content': 'Say hi'}], folder))

    script = Path(__file__).resolve().parents[1] / 'scripts' / 'timing_report.py'
    spec = importlib.util.spec_from_file_location('timing_report_for_harness_test', script)
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)

    summary = report.summarise(report.load(report.log_files(log_dir / timing_log.FILE_NAME)))
    row = summary['models']['claude-code/claude-sonnet-5-5']
    assert row['calls'] == 1 and row['errors'] == 0
    assert row['ttft_ms']['p95'] is not None
    assert row['output_tok_s']['count'] == 1
    assert row['output_tok_s']['p50'] > 0


def test_fast_mode_records_service_tier_and_respond_error_logs_once(workdir, log_dir, tmp_path, monkeypatch):
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', CLAUDE_TIMED)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet', fast_mode=True)
    out = asyncio.run(_run_respond(llm, [{'role': 'user', 'content': 'Fast hi'}], folder))
    assert out.error is None
    assert out.timing['service_tier'] == 'fast'

    monkeypatch.setattr(h, 'find_program', lambda key: None)
    err = asyncio.run(_run_respond(llm, [{'role': 'user', 'content': 'Missing'}], folder))
    assert err.error and err.timing['open_ms'] is None

    records = _records(log_dir)
    assert len(records) == 2
    assert records[0]['service_tier'] == 'fast' and records[0]['error'] is False
    assert records[1]['error'] is True and records[1]['open_ms'] is None


def test_rpc_protocol_turn_records_timing_and_tokens(workdir, log_dir, tmp_path, monkeypatch):
    # Codex in 'full' mode takes the harness_rpc protocol path.
    _install_fake_cli(tmp_path, monkeypatch, 'codex', 'import sys; sys.stdin.read()\n')

    class StubDriver:
        def __init__(self, emit, event_type):
            self._emit = emit
            self._Event = event_type

        def on_request(self, method, params):
            return {}

        def on_notification(self, method, params):
            return None

        def can_steer(self):
            return False

        async def cancel(self):
            return None

        async def run(self, peer, **kwargs):
            self._emit([self._Event(session='rpc-1', activity='Thinking...\n')])
            await asyncio.sleep(0.03)
            self._emit([self._Event(text='RPC answer')])
            self._emit([self._Event(usage={'prompt_tokens': 80, 'completion_tokens': 20, 'cached_tokens': 10})])
            await asyncio.sleep(0.02)

    monkeypatch.setattr(
        h.harness_rpc, 'driver_for',
        lambda key, **kw: StubDriver(kw['emit'], kw['event_type']),
    )
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='codex', model='gpt-6.2-sol', harness_mode='full')
    out = asyncio.run(_run_respond(llm, [{'role': 'user', 'content': 'Run rpc'}], folder))

    assert out.error is None
    assert out.llm_response == 'RPC answer'
    assert out.timing is not None
    assert (0 <= out.timing['open_ms'] <= out.timing['first_event_ms']
            <= out.timing['ttft_ms'] <= out.timing['stream_ms'])
    assert out.timing['ttft_ms'] - out.timing['first_event_ms'] >= 20

    [record] = _records(log_dir)
    assert record['provider'] == 'codex'
    assert record['model'] == 'gpt-6.2-sol'
    assert record['error'] is False
    assert record['cli'] is True
    assert record['whole_message'] is True
    assert (record['prompt_tokens'], record['completion_tokens'], record['cached_tokens']) == (80, 20, 10)


def _load_timing_report():
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'timing_report.py'
    spec = importlib.util.spec_from_file_location('timing_report_for_harness_test', script)
    report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(report)
    return report


def test_non_streamed_claude_result_marks_whole_message_and_avoids_inflated_tok_s(
    workdir, log_dir, tmp_path, monkeypatch,
):
    # Claude Code turn with no text_delta events: the reply arrives only in the
    # final `result` event right before exit, so stream_ms - ttft_ms is tiny.
    script = '''\
        import json, sys, time
        sys.stdin.readline()
        def out(o):
            print(json.dumps(o), flush=True)
        out({'type': 'system', 'subtype': 'init', 'session_id': 'sess-buf', 'model': 'claude-sonnet-5-5'})
        time.sleep(0.15)
        out({'type': 'result', 'subtype': 'success', 'session_id': 'sess-buf', 'result': 'Buffered reply.',
             'usage': {'input_tokens': 100, 'output_tokens': 400}})
    '''
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', script)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet')
    out = asyncio.run(_run_respond(llm, [{'role': 'user', 'content': 'Hi'}], folder))

    assert out.error is None
    assert out.llm_response == 'Buffered reply.'
    assert out.timing['whole_message'] is True

    [record] = _records(log_dir)
    assert record['cli'] is True
    assert record['whole_message'] is True
    assert record['stream_ms'] >= 120

    report = _load_timing_report()
    summary = report.summarise(report.load(report.log_files(log_dir / timing_log.FILE_NAME)))
    row = summary['models']['claude-code/claude-sonnet-5-5']
    expected_rate = 400 / (record['stream_ms'] / 1000.0)
    assert row['output_tok_s']['p50'] == pytest.approx(expected_rate)
    assert row['output_tok_s']['p50'] < 5000  # never inflated by 1-5 ms teardown
    assert row['cli_calls'] == 1
    assert row['whole_message_calls'] == 1


def test_codex_whole_message_with_long_teardown_uses_stream_ms_in_report(
    workdir, log_dir, tmp_path, monkeypatch,
):
    # Even when teardown after agent_message exceeds 50 ms, whole_message=True
    # tells timing_report.py not to subtract ttft_ms.
    script = '''\
        import json, sys, time
        sys.stdin.read()
        def out(o):
            print(json.dumps(o), flush=True)
        out({'type': 'thread.started', 'thread_id': 'th-slow-exit'})
        time.sleep(0.15)
        out({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'Done.'}})
        out({'type': 'turn.completed', 'usage': {'input_tokens': 200, 'output_tokens': 100}})
        time.sleep(0.08)
    '''
    _install_fake_cli(tmp_path, monkeypatch, 'codex', script)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='codex', model='gpt-6.2-sol')
    out = asyncio.run(_run_respond(llm, [{'role': 'user', 'content': 'Go'}], folder))

    assert out.error is None
    assert out.timing['whole_message'] is True
    [record] = _records(log_dir)
    assert record['whole_message'] is True
    assert record['stream_ms'] - record['ttft_ms'] >= 60

    report = _load_timing_report()
    summary = report.summarise(report.load(report.log_files(log_dir / timing_log.FILE_NAME)))
    row = summary['models']['codex/gpt-6.2-sol']
    assert row['output_tok_s']['p50'] == pytest.approx(100 / (record['stream_ms'] / 1000.0))


def test_cancelled_cli_turn_still_finishes_timer_with_error(workdir, log_dir, tmp_path, monkeypatch):
    script = '''\
        import json, sys, time
        sys.stdin.readline()
        print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-cancel', 'model': 'claude-sonnet-5-5'}), flush=True)
        time.sleep(30)
    '''
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', script)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet')

    async def run_and_cancel():
        token = h.turn.set(h.TurnInfo(
            session_id='chat-cancel', folders=(folder,),
            host_process_mode=HostProcessMode.TRUSTED_LOCAL, chat='chat-cancel',
        ))
        try:
            async def consume():
                async for _ in h.stream(llm, [{'role': 'user', 'content': 'Wait'}]):
                    pass

            task = asyncio.create_task(consume())
            await asyncio.sleep(0.15)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            h.turn.reset(token)

    asyncio.run(run_and_cancel())
    [record] = _records(log_dir)
    assert record['kind'] == 'model_call'
    assert record['provider'] == 'claude-code'
    assert record['model'] == 'claude-sonnet-5-5'
    assert record['session'] == 'chat-cancel'
    assert record['error'] is True
    assert record['cli'] is True
    assert record['open_ms'] is not None
    assert record['first_event_ms'] is not None
    assert record['ttft_ms'] is None
    assert record['stream_ms'] >= record['first_event_ms']


def test_execution_control_error_finishes_timer_with_error(workdir, log_dir, tmp_path, monkeypatch):
    from cognitrix.errors import ExecutionControlError

    script = '''\
        import json, sys, time
        sys.stdin.readline()
        def out(o):
            print(json.dumps(o), flush=True)
        out({'type': 'system', 'subtype': 'init', 'session_id': 's-ctrl', 'model': 'claude-sonnet-5-5'})
        out({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'tu-1', 'name': 'Bash', 'input': {'command': 'echo hi'}}
        ]}})
        time.sleep(5)
    '''
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', script)
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    llm = LLM(provider='claude-code', model='sonnet')

    async def abort_on_tool(_card):
        raise ExecutionControlError('paused by user')

    async def run_control_abort():
        token = h.turn.set(h.TurnInfo(
            session_id='chat-ctrl', folders=(folder,),
            host_process_mode=HostProcessMode.TRUSTED_LOCAL, chat='chat-ctrl',
            show_tool=abort_on_tool,
        ))
        try:
            with pytest.raises(ExecutionControlError, match='paused by user'):
                async for _ in h.stream(llm, [{'role': 'user', 'content': 'Run'}]):
                    pass
        finally:
            h.turn.reset(token)

    asyncio.run(run_control_abort())
    [record] = _records(log_dir)
    assert record['kind'] == 'model_call'
    assert record['provider'] == 'claude-code'
    assert record['model'] == 'claude-sonnet-5-5'
    assert record['error'] is True
    assert record['cli'] is True
    assert record['open_ms'] is not None
    assert record['stream_ms'] >= record['open_ms']


def test_resolved_model_prefers_concrete_by_model_over_alias_and_keeps_matching_main(
    workdir, log_dir, tmp_path, monkeypatch,
):
    # No system/init model -> used_model stays empty; modelUsage has concrete IDs.
    script = '''\
        import json, sys
        sys.stdin.readline()
        def out(o):
            print(json.dumps(o), flush=True)
        out({'type': 'stream_event', 'event': {'type': 'content_block_delta',
             'delta': {'type': 'text_delta', 'text': 'Answer'}}})
        out({'type': 'result', 'subtype': 'success', 'session_id': 'sess-m1', 'result': 'Answer',
             'usage': {'input_tokens': 100, 'output_tokens': 20},
             'modelUsage': {
                 'claude-sonnet-5-5-20260101': {'inputTokens': 500, 'outputTokens': 15},
                 'claude-haiku-4-5': {'inputTokens': 50, 'outputTokens': 5},
             }})
    '''
    _install_fake_cli(tmp_path, monkeypatch, 'claude-code', script)
    folder = Folder(str(tmp_path), WRITE, 'work', True)

    # Alias 'sonnet' is not in modelUsage -> resolves to biggest concrete model ID.
    llm_alias = LLM(provider='claude-code', model='sonnet')
    asyncio.run(_run_respond(llm_alias, [{'role': 'user', 'content': 'Hi'}], folder))

    # Concrete configured model present in modelUsage -> kept even if another model had more tokens.
    llm_concrete = LLM(provider='claude-code', model='claude-haiku-4-5')
    asyncio.run(_run_respond(llm_concrete, [{'role': 'user', 'content': 'Hi again'}], folder, chat='chat-2'))

    first, second = _records(log_dir)
    assert first['model'] == 'claude-sonnet-5-5-20260101'
    assert second['model'] == 'claude-haiku-4-5'

