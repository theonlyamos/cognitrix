"""Regression tests for separated reasoning vs reply text across LLMResponse,
harness.stream(), and _ShownText / Session CLI persistence."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix.providers import harness as h
from cognitrix.providers.base import LLM
from cognitrix.sessions import base as sessions_base
from cognitrix.sessions.base import Session, _ShownText
from cognitrix.tools.utils import HostProcessMode, ToolExecutionContext
from cognitrix.utils.llm_response import _PROVIDER_FIELDS, LLMResponse


def test_llm_response_tracks_reasoning_and_text_fields_separately():
    assert {'current_chunk_is_reasoning', 'current_reasoning', 'current_text'} <= _PROVIDER_FIELDS

    r = LLMResponse()
    r.add_reasoning_chunk('Check files')
    assert r.current_chunk_is_reasoning is True
    assert r.current_reasoning == 'Check files'
    assert r.current_text == ''

    r.add_chunk('Use `<think>` in Markdown.')
    assert r.current_chunk_is_reasoning is False
    assert r.current_text == 'Use `<think>` in Markdown.'
    assert r.current_reasoning == ''
    assert r.current_chunk == 'Use `<think>` in Markdown.'

    # JSON answers cannot overwrite the new provider fields.
    r2 = LLMResponse()
    r2.add_chunk('{"current_chunk_is_reasoning": true, "current_reasoning": "fake", "result": "ok"}')
    assert r2.result == 'ok'
    assert r2.current_chunk_is_reasoning is False
    assert r2.current_reasoning == ''


def test_shown_text_separated_mode_keeps_literal_think_tags_in_text(monkeypatch):
    now = [50.0]
    monkeypatch.setattr(sessions_base.time, 'monotonic', lambda: now[0])

    shown = _ShownText()
    shown.add_reasoning('Plan the explanation')
    assert shown.closed_ms() is None
    now[0] = 52.5
    shown.add_text('Wrap reasoning in `<think>` tags.\nMore text after it.')
    assert shown.closed_ms() == 2500
    assert shown.closed_ms() is None

    entry = shown.take_entry()
    assert entry == {
        'content': 'Wrap reasoning in `<think>` tags.\nMore text after it.',
        'words_only': True,
        'reasoning': 'Plan the explanation',
        'reasoning_ms': 2500,
    }


def test_shown_text_separated_mode_handles_text_only_and_multiple_blocks(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(sessions_base.time, 'monotonic', lambda: now[0])

    shown = _ShownText()
    shown.add_text('Here is a bare <think> tag and `</think>`.')
    assert shown.closed_ms() is None
    assert shown.take_entry() == {
        'content': 'Here is a bare <think> tag and `</think>`.',
        'words_only': True,
    }

    shown.add_reasoning('Step 1')
    now[0] = 11.5
    shown.close_reasoning()
    assert shown.closed_ms() == 1500
    shown.add_reasoning('Step 2', done=True, done_ms=800)
    shown.close_reasoning()
    assert shown.closed_ms() == 2300
    shown.add_text('    indented code with <think>')
    assert shown.take_entry() == {
        'content': '    indented code with <think>',
        'words_only': True,
        'reasoning': 'Step 1\n\nStep 2',
        'reasoning_ms': 2300,
    }


def test_shown_text_take_reasoning_in_separated_mode_marks_words_only(monkeypatch):
    now = [20.0]
    monkeypatch.setattr(sessions_base.time, 'monotonic', lambda: now[0])

    shown = _ShownText()
    shown.add_text('Only words mentioning <think>.')
    assert shown.take_reasoning() == {'words_only': True}

    shown2 = _ShownText()
    shown2.add_reasoning('Think first')
    now[0] = 23.0
    shown2.add_text('Reply with <think>.')
    assert shown2.take_reasoning() == {
        'words_only': True,
        'reasoning': 'Think first',
        'reasoning_ms': 3000,
    }


@pytest.mark.asyncio
async def test_harness_stream_separates_reasoning_from_reply_mentioning_think_tag(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    script = tmp_path / 'fake_claude.py'
    script.write_text(
        'import json, sys\n'
        'events = [\n'
        '  {"type": "system", "subtype": "init", "session_id": "s-think"},\n'
        '  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Inspecting markdown."}}},\n'
        '  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Use `<think>` in Markdown.\\nIt should not truncate."}}},\n'
        '  {"type": "result", "subtype": "success", "result": "Use `<think>` in Markdown.\\nIt should not truncate.", "session_id": "s-think"}\n'
        ']\n'
        'for e in events:\n'
        '  print(json.dumps(e), flush=True)\n',
        encoding='utf-8',
    )
    launcher = tmp_path / 'claude'
    launcher.write_text(f'#!/usr/bin/env python3\nimport runpy\nrunpy.run_path({str(script)!r})\n', encoding='utf-8')
    launcher.chmod(0o755)
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(launcher))

    llm = LLM(provider='claude-code', model='sonnet', api_key='signed-in-cli')
    h.turn.set(h.TurnInfo(
        session_id='chat-think-1',
        folders=(SimpleNamespace(root=tmp_path, path=str(tmp_path), label='work', writable=True),),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
    ))
    yielded = []
    try:
        async for item in h.stream(llm, [{'role': 'user', 'content': 'Explain <think>'}]):
            yielded.append((
                item.current_chunk_is_reasoning,
                item.current_reasoning,
                item.current_text,
                item.current_chunk,
            ))
        last = item
    finally:
        h.turn.set(None)

    assert any(is_r and r == 'Inspecting markdown.' and t == '' for is_r, r, t, _ in yielded)
    assert any(
        (not is_r) and t == 'Use `<think>` in Markdown.\nIt should not truncate.' and r == ''
        for is_r, r, t, _ in yielded
    )
    assert last.llm_response == 'Use `<think>` in Markdown.\nIt should not truncate.'
    assert last.thinking == 'Inspecting markdown.'


@pytest.mark.asyncio
async def test_cli_session_turn_persists_words_only_and_emits_reply_saved(tmp_path, monkeypatch):
    from cognitrix.common.folders import WRITE, Folder
    from cognitrix.config import settings
    from cognitrix.models.agent import Agent

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    script = tmp_path / 'fake_claude_session.py'
    script.write_text(
        'import json\n'
        'events = [\n'
        '  {"type": "system", "subtype": "init", "session_id": "s-sess-1"},\n'
        '  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Weigh the markdown example."}}},\n'
        '  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Here is `<think>` and a bare <think> tag.\\nStill visible!"}}},\n'
        '  {"type": "result", "subtype": "success", "result": "Here is `<think>` and a bare <think> tag.\\nStill visible!", "session_id": "s-sess-1"}\n'
        ']\n'
        'for e in events:\n'
        '  print(json.dumps(e), flush=True)\n',
        encoding='utf-8',
    )
    launcher = tmp_path / 'claude'
    launcher.write_text(f'#!/usr/bin/env python3\nimport runpy\nrunpy.run_path({str(script)!r})\n', encoding='utf-8')
    launcher.chmod(0o755)
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(launcher))

    async def no_save(self):
        return None

    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    agent = Agent(
        name='Pip',
        system_prompt='Test',
        tools=[],
        llm=LLM(provider='claude-code', model='sonnet', api_key='signed-in-cli'),
    )
    session = Session(agent_id=str(agent.id))
    events: list[dict] = []

    async def sink(event):
        if isinstance(event, dict):
            events.append(event)

    ctx = ToolExecutionContext(
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        folders=(Folder(str(tmp_path), WRITE, 'work', True),),
    )
    await session('Explain think tags', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True, tool_context=ctx)

    reply = next(m for m in reversed(session.chat) if m.get('role') == 'assistant' and m.get('type') == 'text')
    assert reply['content'] == 'Here is `<think>` and a bare <think> tag.\nStill visible!'
    assert reply['words_only'] is True
    assert reply['reasoning'] == 'Weigh the markdown example.'
    assert reply['reasoning_ms'] >= 1

    saved_events = [e for e in events if e.get('type') == 'reply_saved']
    assert len(saved_events) == 1
    assert saved_events[0]['words'] == 'Here is `<think>` and a bare <think> tag.\nStill visible!'
    assert saved_events[0]['thinking'] == 'Weigh the markdown example.'
    assert saved_events[0]['ms'] == reply['reasoning_ms']


@pytest.mark.asyncio
async def test_cli_tool_card_preamble_with_think_tag_persists_words_only_and_emits_reply_saved(tmp_path, monkeypatch):
    from cognitrix.common.folders import WRITE, Folder
    from cognitrix.config import settings
    from cognitrix.models.agent import Agent

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    script = tmp_path / 'fake_claude_card.py'
    script.write_text(
        'import json\n'
        'events = [\n'
        '  {"type": "system", "subtype": "init", "session_id": "s-card-1"},\n'
        '  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Plan card step"}}},\n'
        '  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Checking `<think>` before running."}}},\n'
        '  {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "ls"}}]}},\n'
        '  {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": "a.py"}]}},\n'
        '  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Final answer with <think>."}}},\n'
        '  {"type": "result", "subtype": "success", "result": "Final answer with <think>.", "session_id": "s-card-1"}\n'
        ']\n'
        'for e in events:\n'
        '  print(json.dumps(e), flush=True)\n',
        encoding='utf-8',
    )
    launcher = tmp_path / 'claude'
    launcher.write_text(f'#!/usr/bin/env python3\nimport runpy\nrunpy.run_path({str(script)!r})\n', encoding='utf-8')
    launcher.chmod(0o755)
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(launcher))

    async def no_save(self):
        return None

    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    agent = Agent(
        name='Pip',
        system_prompt='Test',
        tools=[],
        llm=LLM(provider='claude-code', model='sonnet', api_key='signed-in-cli'),
    )
    session = Session(agent_id=str(agent.id))
    events: list[dict] = []

    async def sink(event):
        if isinstance(event, dict):
            events.append(event)

    ctx = ToolExecutionContext(
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        folders=(Folder(str(tmp_path), WRITE, 'work', True),),
    )
    await session('Run ls', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True, tool_context=ctx)

    tool_call_entry = next(m for m in session.chat if m.get('type') == 'tool_calls')
    assert tool_call_entry['content'] == 'Checking `<think>` before running.'
    assert tool_call_entry['words_only'] is True
    assert tool_call_entry['reasoning'] == 'Plan card step'

    final_entry = next(m for m in reversed(session.chat) if m.get('role') == 'assistant' and m.get('type') == 'text')
    assert final_entry['content'] == 'Final answer with <think>.'
    assert final_entry['words_only'] is True

    saved_events = [e for e in events if e.get('type') == 'reply_saved']
    assert [(e['words'], e.get('thinking')) for e in saved_events] == [
        ('Checking `<think>` before running.', 'Plan card step'),
        ('Final answer with <think>.', None),
    ]
