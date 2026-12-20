"""Latency records go to their own JSONL file whatever the root log level, and
never break the call they time."""
import asyncio
import json
import logging
import types

import pytest

from cognitrix.common import timing_log
from cognitrix.computer import timing as computer_timing
from cognitrix.providers.base import LLMManager, StreamTimer
from cognitrix.tools.utils import ToolExecutionContext, set_execution_context


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    folder = tmp_path / 'logs'
    monkeypatch.setattr(timing_log, 'folder', lambda: folder)
    timing_log.reset()
    yield folder
    timing_log.reset()


def _records(folder):
    lines = (folder / timing_log.FILE_NAME).read_text(encoding='utf-8').splitlines()
    return [json.loads(line) for line in lines]


def test_records_are_json_lines_with_time_kind_and_ids(log_dir):
    root = logging.getLogger()
    before = root.level
    root.setLevel(logging.WARNING)
    try:
        timing_log.emit('turn', session='s1', agent='a1', turn_s=1.5)
        timing_log.emit('prompt_lookups', session='s1', agent='a1', lookups_ms=12.0)
    finally:
        root.setLevel(before)
    first, second = _records(log_dir)
    assert first['kind'] == 'turn' and first['session'] == 's1' and first['agent'] == 'a1' and first['turn_s'] == 1.5
    assert first['ts'].endswith('+00:00')
    assert second['kind'] == 'prompt_lookups'
    log = logging.getLogger(timing_log.LOGGER_NAME)
    assert log.propagate is False and log.level == logging.INFO


def test_an_unwritable_folder_is_survived(tmp_path, monkeypatch, capsys):
    blocker = tmp_path / 'not-a-dir'
    blocker.write_text('x')
    monkeypatch.setattr(timing_log, 'folder', lambda: blocker / 'logs')
    timing_log.reset()
    try:
        timing_log.emit('turn', session='s1', agent='a1', turn_s=1.0)
        timing_log.emit('turn', session='s1', agent='a1', turn_s=2.0)
    finally:
        timing_log.reset()
    assert not (blocker.parent / 'logs').exists()
    assert capsys.readouterr().err == ''


def test_a_failed_write_is_quiet(log_dir, capsys):
    # The folder exists but the file can't be opened: the handler's own write fails.
    log_dir.mkdir()
    log_dir.chmod(0o500)
    try:
        timing_log.emit('turn', turn_s=2.0)
    finally:
        log_dir.chmod(0o700)
    assert not (log_dir / timing_log.FILE_NAME).exists()
    assert capsys.readouterr().err == ''


def test_unserialisable_values_do_not_raise(log_dir):
    timing_log.emit('turn', session=object(), agent='a1', odd={1, 2})
    assert _records(log_dir)[0]['agent'] == 'a1'


def test_a_finished_model_call_is_recorded_once_with_its_tokens(log_dir):
    timer = StreamTimer(provider='openai', model='gpt-x')
    timer.open()
    timer.text()
    timer.tier('priority')
    timer.record(types.SimpleNamespace(), {'prompt_tokens': 1000, 'cached_tokens': 800, 'completion_tokens': 5})
    timer.finish()
    [call] = _records(log_dir)
    assert call['kind'] == 'model_call'
    assert call['provider'] == 'openai' and call['model'] == 'gpt-x'
    assert call['service_tier'] == 'priority' and call['error'] is False
    assert call['prompt_tokens'] == 1000 and call['cached_tokens'] == 800
    assert set(call) >= {'open_ms', 'first_event_ms', 'ttft_ms', 'stream_ms'}
    assert 'completion_tokens' not in call


async def test_a_failed_stream_is_recorded_without_content(log_dir):
    async def create(**params):
        raise RuntimeError('secret prompt text')

    client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    async for _ in LLMManager._handle_streaming_response(
            client, {'model': 'gpt-x', 'messages': [{'role': 'user', 'content': 'hello there'}]}):
        pass
    [call] = _records(log_dir)
    assert call['error'] is True and call['ttft_ms'] is None and call['prompt_tokens'] is None
    raw = (log_dir / timing_log.FILE_NAME).read_text()
    assert 'hello there' not in raw and 'secret prompt' not in raw


async def test_a_computer_action_is_recorded(log_dir):
    async def act():
        set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1', agent_id='a1'))
        token = computer_timing.start_turn()
        try:
            with computer_timing.action('Look At Window', {}):
                pass
            with computer_timing.action('Click Element', {}):
                pass
        finally:
            computer_timing.end_turn(token)

    await asyncio.create_task(act())
    first, second = _records(log_dir)
    assert first['kind'] == 'computer_action' and first['tool'] == 'look_at_window'
    assert first['session'] == 's1' and first['agent'] == 'a1'
    assert first['route'] and first['gap_ms'] is None and first['n'] == 1 and first['looks'] == 1
    assert second['tool'] == 'click_element' and second['gap_ms'] >= 0 and second['n'] == 2


async def test_ids_come_from_the_live_session_outside_tool_calls(log_dir):
    from cognitrix.sessions.base import live_session

    async def call():
        set_execution_context(ToolExecutionContext())
        live_session.set(types.SimpleNamespace(id='chat-1', agent_id='agent-1'))
        timing_log.emit('model_call', provider='p', model='m')

    await asyncio.create_task(call())
    [record] = _records(log_dir)
    assert record['session'] == 'chat-1' and record['agent'] == 'agent-1'


def test_two_processes_sharing_the_file_lose_no_records_across_rotations(tmp_path):
    # Two handlers on one path stand in for the engine and the task worker.
    path = tmp_path / timing_log.FILE_NAME
    fmt = logging.Formatter('%(message)s')
    handlers = []
    for _ in range(2):
        h = timing_log._QuietHandler(path, maxBytes=200, backupCount=50, encoding='utf-8', delay=True)
        h.setFormatter(fmt)
        handlers.append(h)
    sent = [f'{{"n":{i:03d},"pad":"xxxxxxxxxxxxxxxxxxxx"}}' for i in range(60)]
    for i, line in enumerate(sent):
        handlers[i % 2].emit(logging.makeLogRecord({'msg': line, 'levelno': logging.INFO}))
    for h in handlers:
        h.close()
    backups = sorted((p for p in tmp_path.glob(timing_log.FILE_NAME + '.*') if p.suffix != '.lock'),
                     key=lambda p: int(p.suffix[1:]), reverse=True)
    assert len(backups) > 2
    # Oldest backup first, live file last: one process writing into a file the
    # other already rotated away puts records out of order, and once that
    # backup ages out they are deleted.
    got = [line for p in [*backups, path] for line in p.read_text(encoding='utf-8').splitlines()]
    assert got == sent
