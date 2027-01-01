"""Tests for checklist tool detection and step normalization in harness_tools."""
from __future__ import annotations

import json

from cognitrix.providers import harness_tools


def test_checklist_tools_constant_and_detection():
    expected = {
        'update_steps',
        'todowrite',
        'write_todos',
        'todo_list',
        'update_plan',
        'update to-do list',
        'update plan',
    }
    assert expected.issubset(harness_tools.CHECKLIST_TOOLS)

    assert harness_tools.is_checklist_tool('update_steps')
    assert harness_tools.is_checklist_tool('TodoWrite')
    assert harness_tools.is_checklist_tool('Update to-do list', 'todowrite')
    assert harness_tools.is_checklist_tool('Update plan', 'update_plan')
    assert harness_tools.is_checklist_tool('', 'write_todos')
    assert harness_tools.is_checklist_tool('', 'todo_list')
    assert harness_tools.is_checklist_tool('mcp__cognitrix__update_steps')
    assert harness_tools.is_checklist_tool('Update steps')
    assert harness_tools.is_checklist_tool('todo-write')
    assert harness_tools.is_checklist_tool('todo_write')
    assert harness_tools.is_checklist_tool('update-to-do-list')
    assert harness_tools.is_checklist_tool('update_to_do_list')
    assert harness_tools.is_checklist_tool('update_todo_list')
    assert harness_tools.is_checklist_tool('update-plan')

    assert not harness_tools.is_checklist_tool('todoread')
    assert not harness_tools.is_checklist_tool('Read to-do list', 'todoread')
    assert not harness_tools.is_checklist_tool('exitplanmode')
    assert not harness_tools.is_checklist_tool('bash')
    assert not harness_tools.is_checklist_tool('')


def test_extract_steps_antigravity_format():
    steps = harness_tools.extract_steps(
        'update_steps',
        {
            'steps': [
                {'title': 'Read source files', 'status': 'done'},
                {'title': 'Implement module', 'status': 'in_progress'},
                {'title': 'Run unit tests', 'status': 'pending'},
            ]
        },
    )
    assert steps == [
        {'title': 'Read source files', 'status': 'done'},
        {'title': 'Implement module', 'status': 'in_progress'},
        {'title': 'Run unit tests', 'status': 'pending'},
    ]


def test_extract_steps_claude_code_todos_and_items():
    todos_steps = harness_tools.extract_steps(
        'Update to-do list',
        {
            'todos': [
                {'content': 'Inspect schema', 'status': 'completed'},
                {'activeForm': 'Editing handlers', 'status': 'running'},
                {'task': 'Skipped cleanup', 'status': 'canceled'},
            ]
        },
        raw_name='todowrite',
    )
    assert todos_steps == [
        {'title': 'Inspect schema', 'status': 'done'},
        {'title': 'Editing handlers', 'status': 'in_progress'},
        {'title': 'Skipped cleanup', 'status': 'skipped'},
    ]

    items_steps = harness_tools.extract_steps(
        'write_todos',
        json.dumps({'items': [{'title': 'Handle failure', 'status': 'error'}]}),
    )
    assert items_steps == [{'title': 'Handle failure', 'status': 'failed'}]


def test_extract_steps_codex_plan_format():
    steps = harness_tools.extract_steps(
        'Update plan',
        {
            'plan': [
                {'step': 'Locate parser', 'status': 'completed'},
                {'step': 'Patch parser', 'status': 'active'},
                {'title': 'Skip old path', 'status': 'cancelled'},
                {'step': 'Unknown state', 'status': 'weird_status'},
            ]
        },
        raw_name='update_plan',
    )
    assert steps == [
        {'title': 'Locate parser', 'status': 'done'},
        {'title': 'Patch parser', 'status': 'in_progress'},
        {'title': 'Skip old path', 'status': 'skipped'},
        {'title': 'Unknown state', 'status': 'pending'},
    ]


def test_extract_steps_strips_truncates_drops_blanks_and_caps_at_20():
    long_title = '  ' + ('x' * 160) + '  '
    raw_steps = [
        {'title': '   ', 'status': 'done'},
        'not a dict',
        {'title': long_title, 'status': 'done'},
    ] + [{'title': f'Step {i}', 'status': 'pending'} for i in range(25)]

    steps = harness_tools.extract_steps('update_steps', {'steps': raw_steps})
    assert steps is not None
    assert len(steps) == 20
    assert len(steps[0]['title']) == 140
    assert steps[0]['title'] == 'x' * 140
    assert steps[1]['title'] == 'Step 0'
    assert steps[-1]['title'] == 'Step 18'


def test_extract_steps_returns_none_when_invalid_or_empty():
    assert harness_tools.extract_steps('bash', {'steps': [{'title': 'Hi', 'status': 'done'}]}) is None
    assert harness_tools.extract_steps('update_steps', {'steps': []}) is None
    assert harness_tools.extract_steps('update_steps', {'steps': [{'title': '   ', 'status': 'done'}]}) is None
    assert harness_tools.extract_steps('update_steps', None) is None
    assert harness_tools.extract_steps('update_steps', {'steps': 'not json'}) is None
