"""Tests for Part 1 #10: deterministic templated replies."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from cognitrix import app_settings
from cognitrix.common import timing_log
from cognitrix.models import Agent
from cognitrix.models.tool import Tool
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.safety.approval_gate import OPERATION_BLOCKED_PREFIX
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.sessions.templated_replies import (
    ALLOWLISTED_TOOLS,
    is_enabled,
    is_simple_single_intent,
    maybe_template_reply,
    normalize_tool_name,
)
from cognitrix.tools.resilient_tool_wrapper import ToolResult
from cognitrix.tools.utils import EntityRef, ToolCallResult, ToolOutcome
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _reset_templated_setting():
    app_settings.override('COGNITRIX_TEMPLATED_REPLIES', None)
    app_settings.override('COGNITRIX_SPECULATIVE_LOOKUPS', None)
    yield
    app_settings.override('COGNITRIX_TEMPLATED_REPLIES', None)
    app_settings.override('COGNITRIX_SPECULATIVE_LOOKUPS', None)


def _llm() -> LLM:
    return LLM(provider='openai', base_url='http://example.invalid/v1', api_key='sk-test', model='gpt-test')


def _ok_result(text: str, *, entities: list[dict[str, Any]] | None = None,
               warnings: list[str] | None = None, artifacts: list[dict[str, Any]] | None = None,
               tcid: str = 'call_1') -> dict[str, Any]:
    return {
        'tool_call_id': tcid,
        'data': text,
        'success': True,
        'outcome': {
            'status': 'success',
            'text': text,
            'artifacts': list(artifacts or []),
            'entities': list(entities or []),
            'warnings': list(warnings or []),
            'error': None,
        },
    }


def _assert_spec_valid(messages: list[dict[str, Any]]) -> None:
    issued: set[str] = set()
    for m in messages:
        if m.get('role') == 'assistant' and m.get('tool_calls'):
            for tc in m['tool_calls']:
                issued.add(tc['id'])
        if m.get('role') == 'tool':
            assert m.get('tool_call_id') in issued, f'orphan tool message: {m}'


# ---------------------------------------------------------------- settings & hygiene


def test_setting_toggle_via_app_settings():
    assert is_enabled() is True
    app_settings.override('COGNITRIX_TEMPLATED_REPLIES', 'false')
    assert is_enabled() is False
    assert maybe_template_reply(
        'Create a task called Buy milk',
        [{'name': 'Create Task', 'arguments': {'title': 'Buy milk'}, 'tool_call_id': 'c1'}],
        [_ok_result("Task 'Buy milk' created.")],
    ) is None

    app_settings.override('COGNITRIX_TEMPLATED_REPLIES', 'true')
    assert is_enabled() is True


def test_no_raw_os_getenv_in_new_modules():
    root = Path(__file__).resolve().parent.parent / 'cognitrix'
    pattern = re.compile(r'os\.(?:getenv|environ)')
    for rel in ('sessions/templated_replies.py', 'memory/speculative.py'):
        src = (root / rel).read_text(encoding='utf-8')
        assert not pattern.search(src), f'Raw os.getenv/os.environ found in {rel}'


# ---------------------------------------------------------------- allowlist formatting


@pytest.mark.parametrize(
    ('user_text', 'call', 'result', 'expected_substrings'),
    [
        (
            'Create a task called Weekly sync',
            {'name': 'Create Task', 'arguments': {'title': 'Weekly sync', 'description': 'Sync'}, 'tool_call_id': 'c1'},
            _ok_result("Task 'Weekly sync' created.", entities=[{'type': 'task', 'id': 't-42', 'name': 'Weekly sync'}]),
            ('Created task **Weekly sync**', '`t-42`'),
        ),
        (
            'Update task Weekly sync to run daily',
            {'name': 'update_task', 'arguments': {'task_ref': 't-42', 'schedule_cron': '0 9 * * *'}, 'tool_call_id': 'c1'},
            _ok_result("Task 'Weekly sync' updated.", entities=[{'type': 'task', 'id': 't-42', 'name': 'Weekly sync'}]),
            ('Updated task **Weekly sync**', '`t-42`'),
        ),
        (
            'Delete task Old cleanup',
            {'name': 'Delete Task', 'arguments': {'task_ref': 'Old cleanup'}, 'tool_call_id': 'c1'},
            _ok_result("Task 'Old cleanup' deleted.", entities=[{'type': 'task', 'id': 't-9', 'name': 'Old cleanup'}]),
            ('Deleted task **Old cleanup**', '`t-9`'),
        ),
        (
            'Cancel the running nightly backup task',
            {'name': 'Cancel Task Run', 'arguments': {'task_ref': 'Nightly backup'}, 'tool_call_id': 'c1'},
            _ok_result("Run r-7 of 'Nightly backup' cancelled."),
            ("Run r-7 of 'Nightly backup' cancelled.",),
        ),
        (
            'Follow up on the invoice in 30 minutes',
            {'name': 'Follow Up Later', 'arguments': {'what': 'Check invoice reply', 'minutes': 30}, 'tool_call_id': 'c1'},
            _ok_result(
                'I will come back to this chat in about 30 minutes (id fu-1) to check: Check invoice reply. '
                'Tell the person briefly that you will follow up.'
            ),
            ('30 minutes', 'Check invoice reply'),
        ),
        (
            'Remember that I prefer concise summaries',
            {'name': 'Memory', 'arguments': {'action': 'save', 'content': 'Prefers concise summaries'}, 'tool_call_id': 'c1'},
            _ok_result('Memory saved (id abcd1234, global): Prefers concise summaries'),
            ('Saved to memory', '`abcd1234`', 'Prefers concise summaries'),
        ),
        (
            'Forget my old phone number',
            {'name': 'memory', 'arguments': {'action': 'forget', 'memory_id': 'abcd1234'}, 'tool_call_id': 'c1'},
            _ok_result('Memory forgotten (id abcd1234): Old phone 555-0100'),
            ('Forgotten from memory', '`abcd1234`', 'Old phone 555-0100'),
        ),
        (
            'Save notes to ./error_notes.txt',
            {'name': 'Write', 'arguments': {'file_path': './error_notes.txt', 'content': 'hello'}, 'tool_call_id': 'c1'},
            _ok_result('Written to file: /workspace/error_notes.txt\nSize: 5 bytes'),
            ('Saved `/workspace/error_notes.txt`', '5 bytes'),
        ),
        (
            'Update config.py to set DEBUG = False',
            {'name': 'Edit', 'arguments': {'file_path': 'config.py', 'old_string': 'True', 'new_string': 'False'}, 'tool_call_id': 'c1'},
            _ok_result('Replaced 1 occurrence(s) in: /workspace/config.py'),
            ('Updated `/workspace/config.py`', '1 occurrence'),
        ),
        (
            'What is the status of my apps?',
            {'name': 'App Status', 'arguments': {}, 'tool_call_id': 'c1'},
            _ok_result('- Dashboard (app_id app-1, name dashboard): live, version 3'),
            ('Dashboard', 'live', 'version 3'),
        ),
        (
            'What are my tasks?',
            {'name': 'List Tasks', 'arguments': {}, 'tool_call_id': 'c1'},
            _ok_result('2 task(s):\n- Deploy (id t1): completed; schedule: none\n- Lint (id t2): failed; schedule: none'),
            ('2 task(s):', 'Deploy', 'Lint'),
        ),
        (
            'Show details for task t1',
            {'name': 'Get Task', 'arguments': {'task_ref': 't1'}, 'tool_call_id': 'c1'},
            _ok_result('Task: Deploy (id t1)\nStatus: completed\nSchedule: none'),
            ('Task: Deploy (id t1)', 'Status: completed'),
        ),
        (
            'Can you switch the theme to Nord?',
            {'name': 'Set Theme', 'arguments': {'action': 'apply', 'theme': 'Nord'}, 'tool_call_id': 'c1'},
            _ok_result('Theme changed: Nord (light: Nord, dark: Nord, mode: dark). Previous: {"mode": "light"}'),
            ('Updated theme to **Nord**', 'light: Nord, dark: Nord, mode: dark'),
        ),
        (
            'Send me a notification that deploy finished',
            {'name': 'Notify Me', 'arguments': {'title': 'Deploy finished', 'message': 'v1.2 is live'}, 'tool_call_id': 'c1'},
            _ok_result('Notification sent.'),
            ('Notification sent:', '**Deploy finished**', 'v1.2 is live'),
        ),
        (
            'Mark my inbox alerts as read',
            {'name': 'Manage Inbox', 'arguments': {'action': 'dismiss_all', 'kind': 'alerts'}, 'tool_call_id': 'c1'},
            _ok_result('Dismissed 3 alerts.'),
            ('Dismissed 3 alerts.',),
        ),
        (
            'Mark alert n1 as read',
            {'name': 'manage_inbox', 'arguments': {'action': 'mark_read', 'item_ids': ['n1']}, 'tool_call_id': 'c1'},
            _ok_result('Marked alert n1 as read.'),
            ('Marked alert n1 as read.',),
        ),
    ],
)
def test_allowlisted_tools_produce_factual_confirmations(user_text, call, result, expected_substrings):
    reply = maybe_template_reply(user_text, [call], [result], round_index=0)
    assert reply is not None
    for part in expected_substrings:
        assert part in reply
    # Internal agent meta-instructions / undo JSON must never leak to the user.
    assert 'Tell the person briefly' not in reply
    assert 'Previous: {' not in reply


def test_multiple_allowlisted_calls_in_round_zero_render_as_bullets():
    calls = [
        {'name': 'Create Task', 'arguments': {'title': 'Buy milk'}, 'tool_call_id': 'c1'},
        {'name': 'Create Task', 'arguments': {'title': 'Buy bread'}, 'tool_call_id': 'c2'},
    ]
    results = [
        _ok_result("Task 'Buy milk' created.", tcid='c1'),
        _ok_result("Task 'Buy bread' created.", tcid='c2'),
    ]
    reply = maybe_template_reply('Create tasks for milk and bread', calls, results, round_index=0)
    assert reply == '- Created task **Buy milk**.\n- Created task **Buy bread**.'


def test_normalize_tool_name_handles_aliases():
    assert normalize_tool_name('Write') == 'write_file'
    assert normalize_tool_name('Edit') == 'edit_file'
    assert normalize_tool_name('Create_Task') == 'create_task'
    assert normalize_tool_name('Follow Up Later') == 'follow_up_later'
    assert len(ALLOWLISTED_TOOLS) == 14


# ---------------------------------------------------------------- rejections


def test_rejects_non_allowlisted_or_mixed_tools():
    assert maybe_template_reply(
        'Read notes.txt',
        [{'name': 'Read', 'arguments': {'file_path': 'notes.txt'}, 'tool_call_id': 'c1'}],
        [_ok_result('File: notes.txt\nLines: 1-1 of 1\n\n     1: hi')],
    ) is None

    # Mixed allowlisted + non-allowlisted must NOT short-circuit.
    assert maybe_template_reply(
        'Save notes.txt',
        [
            {'name': 'Write', 'arguments': {'file_path': 'notes.txt', 'content': 'x'}, 'tool_call_id': 'c1'},
            {'name': 'Bash', 'arguments': {'command': 'ls'}, 'tool_call_id': 'c2'},
        ],
        [
            _ok_result('Written to file: notes.txt\nSize: 1 bytes', tcid='c1'),
            _ok_result('notes.txt', tcid='c2'),
        ],
    ) is None


@pytest.mark.parametrize(
    ('call', 'output'),
    [
        ({'name': 'memory', 'arguments': {'action': 'search', 'query': 'coffee'}, 'tool_call_id': 'c1'}, '- Likes coffee (id a1)'),
        ({'name': 'memory', 'arguments': {'action': 'update', 'memory_id': 'a1', 'content': 'Tea'}, 'tool_call_id': 'c1'}, 'Memory updated (id a1, global): Tea'),
        ({'name': 'manage_inbox', 'arguments': {'action': 'accept_offer', 'item_ids': ['o1']}, 'tool_call_id': 'c1'}, 'Accepted "Draft reply".'),
        ({'name': 'manage_inbox', 'arguments': {'action': 'approve_skill_draft', 'item_ids': ['d1']}, 'tool_call_id': 'c1'}, 'Saved "foo" as skill.'),
        ({'name': 'manage_inbox', 'arguments': {'action': 'dismiss_all', 'kind': 'all'}, 'tool_call_id': 'c1'}, 'Dismissed 1 alert and 1 offer.'),
        ({'name': 'manage_inbox', 'arguments': {'action': 'dismiss_all', 'kind': 'offers'}, 'tool_call_id': 'c1'}, 'Dismissed 1 offer.'),
        ({'name': 'manage_inbox', 'arguments': {'action': 'dismiss', 'item_ids': ['o1']}, 'tool_call_id': 'c1'}, 'Dismissed 1: offer "Draft reply".'),
    ],
)
def test_rejects_disallowed_subactions(call, output):
    assert maybe_template_reply('Update that for me', [call], [_ok_result(output)]) is None


@pytest.mark.parametrize(
    ('call', 'result'),
    [
        # Explicit failure status
        (
            {'name': 'Create Task', 'arguments': {'title': 'T'}, 'tool_call_id': 'c1'},
            {'tool_call_id': 'c1', 'data': 'Failed', 'success': False, 'outcome': {'status': 'error', 'text': 'Failed', 'error': {'code': 'bad', 'message': 'Failed'}}},
        ),
        # Denied outcome
        (
            {'name': 'Delete Task', 'arguments': {'task_ref': 'T'}, 'tool_call_id': 'c1'},
            {'tool_call_id': 'c1', 'data': f'{OPERATION_BLOCKED_PREFIX}: denied', 'success': False, 'outcome': {'status': 'denied', 'text': f'{OPERATION_BLOCKED_PREFIX}: denied'}},
        ),
        # Plain string error from Write/Edit wrapped with success=True
        (
            {'name': 'Write', 'arguments': {'file_path': 'x.txt', 'content': 'a'}, 'tool_call_id': 'c1'},
            _ok_result('Error: Permission denied writing to: x.txt'),
        ),
        (
            {'name': 'Edit', 'arguments': {'file_path': 'x.txt', 'old_string': 'a', 'new_string': 'b'}, 'tool_call_id': 'c1'},
            _ok_result('Error: File not found: x.txt'),
        ),
        # Truncated output
        (
            {'name': 'List Tasks', 'arguments': {}, 'tool_call_id': 'c1'},
            _ok_result('50 task(s):\n- A\n[Output truncated at 32000 characters]'),
        ),
        # Approval waiting / memory proposal
        (
            {'name': 'Memory', 'arguments': {'action': 'save', 'content': 'Fact'}, 'tool_call_id': 'c1'},
            _ok_result("Memory proposed (id abcd1234, global): Fact\nIt is waiting for their OK in the chat."),
        ),
        # Memory near-duplicate follow-up directive
        (
            {'name': 'Memory', 'arguments': {'action': 'save', 'content': 'Fact'}, 'tool_call_id': 'c1'},
            _ok_result(
                'Memory saved (id abcd1234, global): Fact\n'
                'You also remember, on what may be the same subject:\n- Old fact\n'
                'If one of these is about the same thing, update it.'
            ),
        ),
        # Theme follow-up artwork directive
        (
            {'name': 'Set Theme', 'arguments': {'action': 'apply', 'theme': 'Custom'}, 'tool_call_id': 'c1'},
            _ok_result(
                'Theme changed: Custom (light: Custom, dark: Custom, mode: dark). Previous: {}\n'
                'This theme has no artwork yet. Next, without waiting to be asked: draw animated artwork.'
            ),
        ),
        # Image attachment in outcome artifacts
        (
            {'name': 'App Status', 'arguments': {'app_id': 'a1'}, 'tool_call_id': 'c1'},
            _ok_result('App is live', artifacts=[{'id': 'art-1', 'mime_type': 'image/png', 'filename': 'shot.png'}]),
        ),
        # App status with last error
        (
            {'name': 'App Status', 'arguments': {'app_id': 'a1'}, 'tool_call_id': 'c1'},
            _ok_result('"Dash" (app_id a1): failed, live version none\nLast error: crashed'),
        ),
        # Non-benign warning (start_now failed to queue)
        (
            {'name': 'Create Task', 'arguments': {'title': 'T', 'start_now': True}, 'tool_call_id': 'c1'},
            _ok_result("Task 'T' created.", warnings=['Task was saved, but it could not be queued to start now.']),
        ),
        # Untrusted content block in get_task
        (
            {'name': 'Get Task', 'arguments': {'task_ref': 't1'}, 'tool_call_id': 'c1'},
            _ok_result('Task: T (id t1)\n\n[Untrusted content from run r1]\nHello'),
        ),
    ],
)
def test_rejects_unclean_or_special_tool_results(call, result):
    assert maybe_template_reply('Do this simple action', [call], [result], round_index=0) is None


def test_rejects_subsequent_tool_rounds():
    call = {'name': 'Create Task', 'arguments': {'title': 'T'}, 'tool_call_id': 'c1'}
    res = _ok_result("Task 'T' created.")
    assert maybe_template_reply('Create a task called T', [call], [res], round_index=1) is None
    assert maybe_template_reply('Create a task called T', [call], [res], round_index=2) is None


@pytest.mark.parametrize(
    'text',
    [
        '',
        '   ',
        'Create a task to review budget and then email Sarah',
        'Update task t1 and explain why it failed',
        'List my tasks and tell me which one is most urgent',
        'Save notes.txt and also run the tests',
        'Create a task for Friday. Check my inbox afterwards.',
        '1. Create a task\n2. Notify me',
        '- Save a.txt\n- Edit b.txt',
        'Write hello to a.txt; edit b.txt',
        'Why did my app fail?',
        'How does task scheduling work?',
        'Get task t1 and summarize the output',
        'Check app status and debug the crash',
        'Summarize task t1',
        'Debug my dashboard app',
        'Review my tasks',
        'Compare my scheduled tasks with completed tasks',
        'Create a task called Deploy — did yesterday fail?',
        'List tasks? And what about apps?',
    ],
)
def test_complex_user_requests_are_rejected(text):
    assert is_simple_single_intent(text) is False


@pytest.mark.parametrize(
    'text',
    [
        'Create a task called Weekly sync',
        'Create a task to review Q4 budget',
        'Update config.py to set DEBUG = False',
        'Remember that I like tea and coffee',
        'Can you switch the theme to Nord?',
        'What are my tasks?',
        'Write "hello. World." to notes.txt',
        'Update task t1 at 9 a.m. tomorrow',
        'Mark my inbox alerts as read',
    ],
)
def test_simple_single_intent_requests_pass(text):
    assert is_simple_single_intent(text) is True


# ---------------------------------------------------------------- Session integration


@pytest.mark.asyncio
async def test_session_short_circuits_and_records_timing_and_history(monkeypatch, tmp_path):
    log_folder = tmp_path / 'logs'
    monkeypatch.setattr(timing_log, 'folder', lambda: log_folder)
    timing_log.reset()

    create_tool = Tool(name='Create Task', description='Create a task', parameters={})
    agent = Agent(name='Assistant', llm=_llm(), system_prompt='sys', tools=[create_tool], permission_level='allow')
    session = Session(id='sess-tpl-1', agent_id='agent-tpl-1')

    llm_calls = 0

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        nonlocal llm_calls
        llm_calls += 1
        resp = LLMResponse()
        if llm_calls == 1:
            resp.tool_calls = [{
                'name': 'Create Task',
                'arguments': {'title': 'Buy milk', 'description': 'From store'},
                'tool_call_id': 'tc-1',
            }]
        else:
            resp.add_chunk('LLM second round should never be called')
        if stream:
            async def _gen():
                yield resp
            return _gen()
        return resp

    async def fake_run_tool(self, tool, params, **kw):
        outcome = ToolOutcome.success(
            "Task 'Buy milk' created.",
            entities=[EntityRef(type='task', id='task-99', name='Buy milk')],
        )
        return ToolResult(success=True, data=ToolCallResult(tool_name=tool.name, content=outcome.text, outcome=outcome))

    async def fake_save(self):
        return None

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda _n: create_tool))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    monkeypatch.setattr(Session, 'save', fake_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    events: list[dict[str, Any]] = []

    async def sink(payload=None, *a, **k):
        if isinstance(payload, dict):
            events.append(payload)

    try:
        await session(
            'Create a task called Buy milk',
            agent,
            interface='web',
            stream=True,
            output=sink,
            wsquery={'type': 'generate', 'action': 'chat_message'},
            save_history=True,
        )
    finally:
        records = [
            json.loads(line)
            for line in (log_folder / timing_log.FILE_NAME).read_text(encoding='utf-8').splitlines()
        ]
        timing_log.reset()

    assert llm_calls == 1, 'Templated reply should skip the second LLM round'

    # Output callback received tool started -> completed -> templated reply -> reply_saved
    content_events = [e for e in events if e.get('type') == 'generate' and e.get('content')]
    assert len(content_events) == 1
    assert 'Created task **Buy milk** (`task-99`).' in content_events[0]['content']
    saved_events = [e for e in events if e.get('type') == 'reply_saved' and e.get('words')]
    assert saved_events and 'Buy milk' in saved_events[-1]['words']

    # Session history sequence: User -> assistant(tool_calls) -> tool -> assistant(text) -> turn_timing
    roles_types = [(m.get('role'), m.get('type')) for m in session.chat]
    assert roles_types == [
        ('User', 'text'),
        ('assistant', 'tool_calls'),
        ('tool', None),
        ('assistant', 'text'),
        ('system', 'turn_timing'),
    ]
    assert session.chat[3]['templated_reply'] is True
    assert 'Buy milk' in session.chat[3]['content']
    assert session.chat[4]['templated_reply'] is True

    # OpenAI message format validity
    _assert_spec_valid(LLMManager.format_query(_llm(), [{'role': 'system', 'content': 's'}, *session.chat]))

    # Timing log recorded templated_reply=True
    turn_records = [r for r in records if r.get('kind') == 'turn']
    assert len(turn_records) == 1
    assert turn_records[0]['templated_reply'] is True
    assert turn_records[0]['tool_rounds'] == 1


@pytest.mark.asyncio
async def test_session_skips_templating_when_disabled_or_complex(monkeypatch):
    create_tool = Tool(name='Create Task', description='Create a task', parameters={})
    agent = Agent(name='Assistant', llm=_llm(), system_prompt='sys', tools=[create_tool], permission_level='allow')

    async def fake_run_tool(self, tool, params, **kw):
        return ToolResult(success=True, data="Task 'Buy milk' created.")

    async def fake_save(self):
        return None

    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda _n: create_tool))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    monkeypatch.setattr(Session, 'save', fake_save)

    # Case 1: Disabled via app_settings
    app_settings.override('COGNITRIX_TEMPLATED_REPLIES', 'false')
    calls = 0

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        nonlocal calls
        calls += 1
        resp = LLMResponse()
        if calls == 1:
            resp.tool_calls = [{'name': 'Create Task', 'arguments': {'title': 'Buy milk'}, 'tool_call_id': 'tc-1'}]
        else:
            resp.add_chunk('All set from the LLM!')
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    s1 = Session(id='sess-off', agent_id='a1')
    await s1('Create a task called Buy milk', agent, 'cli', False, lambda *a, **k: None)
    assert calls == 2
    assert s1.chat[-2]['content'] == 'All set from the LLM!'
    assert 'templated_reply' not in s1.chat[-1]

    # Case 2: Enabled, but complex multi-step prompt
    app_settings.override('COGNITRIX_TEMPLATED_REPLIES', 'true')
    calls = 0
    s2 = Session(id='sess-complex', agent_id='a1')
    await s2('Create a task called Buy milk and explain why it matters', agent, 'cli', False, lambda *a, **k: None)
    assert calls == 2
    assert s2.chat[-2]['content'] == 'All set from the LLM!'
    assert 'templated_reply' not in s2.chat[-1]


@pytest.mark.asyncio
async def test_session_does_not_short_circuit_when_user_steers_mid_tool(monkeypatch):
    chat_runs._RUNS.clear()
    create_tool = Tool(name='Create Task', description='Create a task', parameters={})
    agent = Agent(name='Assistant', llm=_llm(), system_prompt='sys', tools=[create_tool], permission_level='allow')
    session = Session(id='sess-steer-tpl', agent_id='a1')
    run = chat_runs.start_run('u', 'a1', 'sess-steer-tpl', prompt='Create a task called Buy milk')
    run.steerable = True

    calls = 0

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        nonlocal calls
        calls += 1
        resp = LLMResponse()
        if calls == 1:
            resp.tool_calls = [{'name': 'Create Task', 'arguments': {'title': 'Buy milk'}, 'tool_call_id': 'tc-1'}]
        else:
            resp.add_chunk('Updated with your follow-up note.')
        return resp

    async def fake_run_tool(self, tool, params, **kw):
        run.steer('Actually make it oat milk')
        return ToolResult(success=True, data="Task 'Buy milk' created.")

    async def fake_save(self):
        return None

    async def sink(*a, **k):
        return None

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda _n: create_tool))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    monkeypatch.setattr(Session, 'save', fake_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    token = chat_runs.current_run.set(run)
    try:
        await session('Create a task called Buy milk', agent, 'web', False, sink, {'type': 'generate'}, True)
    finally:
        chat_runs.current_run.reset(token)
        chat_runs._RUNS.clear()

    assert calls == 2
    assert any(m.get('type') == 'steer' for m in session.chat)
    assert session.chat[-2]['content'] == 'Updated with your follow-up note.'


# ---------------------------------------------------------------- H12 / Codex P1 #1 / M8 / L5 regressions


@pytest.mark.parametrize(
    'text',
    [
        # Codex P1 #1 & broad/open-ended scope cues
        'Rename foo to bar throughout the project',
        'Replace old_api everywhere',
        'Update copyright header in all files',
        'Rename helper across services',
        'Refactor the entire module',
        'Clean up the whole folder',
        'Update the codebase version',
        'Rename variable in the repo',
        'Fix the remaining imports',
        'Update config.py and also bump version',
        'Edit config.py then run tests',
        'Update config.py after checking logs',
        'Create a task before the standup',
        # @mentions
        '@Leader create a task called Weekly sync and @Writer draft the agenda',
        '@Researcher list my tasks',
        # Expanded and <verb> follow-up actions
        'Edit config.py to set DEBUG = False and restart the dev server',
        'Create a task called Launch prep and draft an announcement post',
        'Create a task for Friday and book the conference room',
        'Create a task for Friday and schedule a follow-up',
        'Delete task Old job and cancel the reminder',
        'Remember my number and call support',
        'Save notes.txt and translate it to Spanish',
        'Edit config.py and format it',
        'Create a task called Release and post an update',
        'Save summary.md and share it with ops',
        'Edit index.html and publish the app',
        'Save notes.txt and copy it to backup',
        'Save notes.txt and move it to archive',
        'Edit requirements.txt and install dependencies',
        'Update config.py and add a test',
        'Update config.py and remove unused imports',
    ],
)
def test_h12_codex_p1_rejects_broad_scope_mentions_and_multi_action_prompts(text):
    assert is_simple_single_intent(text) is False


def test_h12_codex_p1_edit_write_require_explicit_single_named_file():
    edit_call = {
        'name': 'Edit',
        'arguments': {'file_path': '/repo/src/config.py', 'old_string': 'foo', 'new_string': 'bar'},
        'tool_call_id': 'c1',
    }
    edit_res = _ok_result('Replaced 1 occurrence(s) in: /repo/src/config.py')

    # Codex P1 #1: open-ended rename after one Edit must NOT short-circuit.
    assert maybe_template_reply('Rename foo to bar throughout the project', [edit_call], [edit_res]) is None
    # Even without "throughout the project", omitting the target filename must NOT short-circuit.
    assert maybe_template_reply('Rename foo to bar', [edit_call], [edit_res]) is None
    # Naming a different directory prefix must NOT match.
    assert maybe_template_reply('Update other/config.py to set foo = bar', [edit_call], [edit_res]) is None
    # Multiple Edit calls in one batch must NOT short-circuit.
    assert maybe_template_reply(
        'Update src/config.py to set foo = bar',
        [edit_call, {**edit_call, 'tool_call_id': 'c2'}],
        [edit_res, _ok_result('Replaced 1 occurrence(s) in: /repo/src/config.py', tcid='c2')],
    ) is None

    # Explicitly naming that single file's path or basename with no broader cues still short-circuits.
    ok_reply = maybe_template_reply('Update src/config.py to set foo = bar', [edit_call], [edit_res])
    assert ok_reply == 'Updated `/repo/src/config.py` (replaced 1 occurrence).'

    # Email address is NOT rejected as an @mention.
    mem_reply = maybe_template_reply(
        'Remember my email is alice@example.com',
        [{'name': 'Memory', 'arguments': {'action': 'save', 'content': 'Email is alice@example.com'}, 'tool_call_id': 'c1'}],
        [_ok_result('Memory saved (id abcd1234, global): Email is alice@example.com')],
    )
    assert mem_reply is not None and 'alice@example.com' in mem_reply


def test_m8_app_status_only_allowlisted_when_app_id_empty():
    list_call = {'name': 'App Status', 'arguments': {}, 'tool_call_id': 'c1'}
    list_res = _ok_result('- Dashboard (app_id app-1, name dashboard): live, version 3')
    assert maybe_template_reply('What is the status of my apps?', [list_call], [list_res]) is not None

    single_call = {'name': 'App Status', 'arguments': {'app_id': 'dashboard'}, 'tool_call_id': 'c1'}
    single_res = _ok_result(
        '"Dashboard" (app_id app-1): running, live version 3, runs on python, start command: uvicorn app:app, folder: /apps/dash\n'
        'Log:\nINFO: Started server process [123]\nOOMKilled'
    )
    assert maybe_template_reply('Is my dashboard app healthy?', [single_call], [single_res]) is None


def test_l5_sandbox_suffix_outside_backticks_and_benign_warnings_included():
    w_reply = maybe_template_reply(
        'Write hello to notes.txt',
        [{'name': 'Write', 'arguments': {'file_path': 'notes.txt', 'content': 'hello'}, 'tool_call_id': 'c1'}],
        [_ok_result('Written to file: /app/notes.txt (sandbox)\nSize: 5 bytes')],
    )
    assert w_reply == 'Saved `/app/notes.txt` (sandbox) (5 bytes).'

    e_reply = maybe_template_reply(
        'Update config.py to set DEBUG = False',
        [{'name': 'Edit', 'arguments': {'file_path': 'config.py', 'old_string': 'True', 'new_string': 'False'}, 'tool_call_id': 'c1'}],
        [_ok_result('Replaced 2 occurrence(s) in: /app/config.py (sandbox)')],
    )
    assert e_reply == 'Updated `/app/config.py` (sandbox) (replaced 2 occurrences).'

    c_reply = maybe_template_reply(
        'Create new_file.py',
        [{'name': 'Edit', 'arguments': {'file_path': 'new_file.py', 'old_string': '', 'new_string': 'x', 'create_if_missing': True}, 'tool_call_id': 'c1'}],
        [_ok_result('Created file with content: /app/new_file.py (sandbox)')],
    )
    assert c_reply == 'Created `/app/new_file.py` (sandbox).'

    u_reply = maybe_template_reply(
        'Update task Weekly sync to run daily',
        [{'name': 'update_task', 'arguments': {'task_ref': 't-42', 'schedule_cron': '0 9 * * *'}, 'tool_call_id': 'c1'}],
        [_ok_result(
            "Task 'Weekly sync' updated.",
            entities=[{'type': 'task', 'id': 't-42', 'name': 'Weekly sync'}],
            warnings=['A run is in progress; the changes apply to future runs.'],
        )],
    )
    assert u_reply is not None
    assert 'Updated task **Weekly sync** (`t-42`).' in u_reply
    assert 'A run is in progress; the changes apply to future runs.' in u_reply


@pytest.mark.asyncio
async def test_h12_session_skips_templating_in_team_task_and_kept_media_turns(monkeypatch):
    from cognitrix.tools.utils import ToolExecutionContext

    create_tool = Tool(name='Create Task', description='Create a task', parameters={})
    agent = Agent(name='Assistant', llm=_llm(), system_prompt='sys', tools=[create_tool], permission_level='allow')

    async def fake_run_tool(self, tool, params, **kw):
        return ToolResult(success=True, data="Task 'Weekly sync' created.")

    async def fake_save(self):
        return None

    async def sink(*_a, **_k):
        return None

    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda _n: create_tool))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    monkeypatch.setattr(Session, 'save', fake_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    cases = [
        # Team group chat (must not skip round 2 so agent can @mention teammates)
        (Session(id='s-team', agent_id='a1', team_id='team-1', group_chat=True), 'web', None),
        # Task run (must not skip autonomous task verification)
        (Session(id='s-task', agent_id='a1', task_id='task-1'), 'task', None),
        # Kept document capabilities
        (Session(id='s-doc', agent_id='a1'), 'web', ToolExecutionContext(document_capabilities=('doc-cap-1',))),
        # Kept selected image artifact
        (Session(id='s-img', agent_id='a1'), 'web', ToolExecutionContext(selected_image_artifact_id='img-1')),
    ]

    for sess, iface, tctx in cases:
        calls = 0

        async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
            nonlocal calls
            calls += 1
            resp = LLMResponse()
            if calls == 1:
                resp.tool_calls = [{'name': 'Create Task', 'arguments': {'title': 'Weekly sync'}, 'tool_call_id': 'tc-1'}]
            else:
                resp.add_chunk('LLM completed round 2.')
            return resp

        monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
        await sess(
            'Create a task called Weekly sync',
            agent,
            interface=iface,
            stream=False,
            output=sink,
            tool_context=tctx,
            save_history=True,
        )
        assert calls == 2, f'Expected 2 LLM rounds for session {sess.id} (interface={iface})'
        assert sess.chat[-2]['content'] == 'LLM completed round 2.'
        assert 'templated_reply' not in sess.chat[-1]


@pytest.mark.asyncio
async def test_h14_templated_reply_turn_propagates_service_tier(monkeypatch):
    create_tool = Tool(name='Create Task', description='Create a task', parameters={})
    agent = Agent(name='Assistant', llm=_llm(), system_prompt='sys', tools=[create_tool], permission_level='allow')
    session = Session(id='sess-tpl-tier', agent_id='agent-tpl-tier')

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        resp = LLMResponse()
        resp.tool_calls = [{
            'name': 'Create Task',
            'arguments': {'title': 'Buy milk'},
            'tool_call_id': 'tc-1',
        }]
        resp.timing = {'open_ms': 10, 'ttft_ms': 20, 'stream_ms': 30, 'service_tier': 'priority'}
        if stream:
            async def _gen():
                yield resp
            return _gen()
        return resp

    async def fake_run_tool(self, tool, params, **kw):
        return ToolResult(success=True, data="Task 'Buy milk' created.")

    async def fake_save(self):
        return None

    events: list[dict[str, Any]] = []

    async def sink(payload=None, *a, **k):
        if isinstance(payload, dict):
            events.append(payload)

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda _n: create_tool))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    monkeypatch.setattr(Session, 'save', fake_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    await session(
        'Create a task called Buy milk',
        agent,
        interface='web',
        stream=True,
        output=sink,
        wsquery={'type': 'generate', 'action': 'chat_message'},
        save_history=True,
    )

    assert session.last_service_tier == 'priority'
    assert session.chat[-1]['type'] == 'turn_timing'
    assert session.chat[-1]['templated_reply'] is True
    assert session.chat[-1]['service_tier'] == 'priority'
    assert any(e.get('type') == 'reply_saved' and e.get('service_tier') == 'priority' for e in events)
