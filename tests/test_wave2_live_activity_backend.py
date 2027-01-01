"""Wave 2 backend wiring tests for dedicated thinking events, run_steps,
run_gist, run_preview, Quick Ask filtering, and ChatRun coalescing."""

from __future__ import annotations

import asyncio
import base64
import io
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from cognitrix.common.folders import WRITE, Folder
from cognitrix.models.agent import Agent
from cognitrix.models.tool import Tool
from cognitrix.providers.base import LLM
from cognitrix.sessions import quick_ask as qa
from cognitrix.sessions import run_gist as run_gist_mod
from cognitrix.sessions import run_preview as run_preview_mod
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.tools import misc as tools_misc
from cognitrix.tools.resilient_tool_wrapper import ToolResult
from cognitrix.tools.utils import HostProcessMode, ToolExecutionContext
from cognitrix.utils.llm_response import LLMResponse


def _png_data_url(width: int = 80, height: int = 40, color: tuple[int, int, int] = (20, 120, 220)) -> str:
    img = Image.new('RGB', (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')


def _make_fake_claude(tmp_path, monkeypatch, events: list[dict[str, Any]], name: str = 'fake_claude.py') -> None:
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    script = tmp_path / name
    script.write_text(
        'import json\n'
        f'events = {events!r}\n'
        'for e in events:\n'
        '    print(json.dumps(e), flush=True)\n',
        encoding='utf-8',
    )
    launcher = tmp_path / 'claude'
    launcher.write_text(f'#!/usr/bin/env python3\nimport runpy\nrunpy.run_path({str(script)!r})\n', encoding='utf-8')
    launcher.chmod(0o755)
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(launcher))


# ---------------------------------------------------------------------------
# 1. Dedicated `thinking` SSE event for CLI harnesses + Quick Ask filtering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_harness_emits_dedicated_thinking_and_thinking_time_not_wrapped_generate(tmp_path, monkeypatch):
    _make_fake_claude(
        tmp_path,
        monkeypatch,
        [
            {'type': 'system', 'subtype': 'init', 'session_id': 's-w2-1'},
            {
                'type': 'stream_event',
                'event': {
                    'type': 'content_block_delta',
                    'delta': {'type': 'thinking_delta', 'thinking': 'Checking markdown tags.'},
                },
            },
            {
                'type': 'stream_event',
                'event': {
                    'type': 'content_block_delta',
                    'delta': {'type': 'text_delta', 'text': 'Use `<think>` literally.'},
                },
            },
            {
                'type': 'result',
                'subtype': 'success',
                'result': 'Use `<think>` literally.',
                'session_id': 's-w2-1',
            },
        ],
    )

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
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    ctx = ToolExecutionContext(
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        folders=(Folder(str(tmp_path), WRITE, 'work', True),),
    )
    await session('Explain tags', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True, tool_context=ctx)

    thinking_events = [e for e in events if e.get('type') == 'thinking']
    assert len(thinking_events) >= 1
    thinking_joined = ''.join(e.get('content', '') for e in thinking_events)
    assert thinking_joined == 'Checking markdown tags.'
    assert '<think>' not in thinking_joined

    gen_events = [e for e in events if e.get('type') == 'generate']
    assert ''.join(e.get('content', '') for e in gen_events) == 'Use `<think>` literally.'
    assert all('Checking markdown tags.' not in str(e.get('content', '')) for e in gen_events)
    assert all('</think>' not in str(e.get('content', '')) for e in gen_events)

    time_events = [e for e in events if e.get('type') == 'thinking_time']
    assert len(time_events) == 1
    assert time_events[0]['ms'] >= 1
    first_think_idx = next(i for i, e in enumerate(events) if e.get('type') == 'thinking')
    first_time_idx = next(i for i, e in enumerate(events) if e.get('type') == 'thinking_time')
    assert first_think_idx < first_time_idx


@pytest.mark.asyncio
async def test_cli_harness_closing_marker_and_cli_interface_and_fallback(tmp_path, monkeypatch):
    from cognitrix.sessions import base as sessions_base

    now = [100.0]
    monkeypatch.setattr(sessions_base.time, 'monotonic', lambda: now[0])

    async def no_save(self):
        return None

    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwargs):
        async def gen():
            r = LLMResponse()
            r.add_reasoning_chunk('Step A')
            r.current_chunk = '<think>Step A'
            yield r
            now[0] += 1.5
            # Closing marker only: is_reasoning=True, cur_reasoning='', cur_text=''
            r.current_chunk_is_reasoning = True
            r.current_reasoning = ''
            r.current_text = ''
            r.current_chunk = '\n</think>\n'
            yield r
            r.add_chunk('Answer.')
            yield r

        return gen()

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    agent = Agent(
        name='Pip',
        system_prompt='Test',
        tools=[],
        llm=LLM(provider='claude-code', model='sonnet', api_key='signed-in-cli'),
    )
    ctx = ToolExecutionContext(
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        folders=(Folder(str(tmp_path), WRITE, 'work', True),),
    )

    # Web interface: closing marker emits thinking_time, NOT generate.
    session_web = Session(agent_id=str(agent.id))
    web_events: list[dict[str, Any]] = []

    async def web_sink(ev: Any) -> None:
        if isinstance(ev, dict):
            web_events.append(ev)

    await session_web('Hi', agent, 'web', True, web_sink, {'type': 'generate', 'action': 'chat'}, True, tool_context=ctx)
    assert [e for e in web_events if e.get('type') == 'thinking'] == [{'type': 'thinking', 'content': 'Step A'}]
    assert [e for e in web_events if e.get('type') == 'thinking_time'] == [{'type': 'thinking_time', 'ms': 1500}]
    assert [e['content'] for e in web_events if e.get('type') == 'generate'] == ['Answer.']

    # CLI interface: keeps raw response.current_chunk output unchanged.
    session_cli = Session(agent_id=str(agent.id))
    cli_chunks: list[str] = []

    def cli_sink(*args: Any, **kwargs: Any) -> None:
        if args:
            cli_chunks.append(str(args[0]))

    await session_cli('Hi', agent, 'cli', True, cli_sink, None, True, tool_context=ctx)
    assert ''.join(cli_chunks) == '<think>Step A\n</think>\nAnswer.'

    # Legacy fallback path: chunk with only current_chunk (no separated fields) still emits generate.
    async def fake_legacy_generate(llm, prompt, stream=False, tools=None, **kwargs):
        async def gen():
            r = LLMResponse()
            r.current_chunk = '<think>Legacy\n</think>\nHello'
            r.llm_response = 'Hello'
            yield r

        return gen()

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_legacy_generate))
    session_legacy = Session(agent_id=str(agent.id))
    legacy_events: list[dict[str, Any]] = []

    async def legacy_sink(ev: Any) -> None:
        if isinstance(ev, dict):
            legacy_events.append(ev)

    await session_legacy('Hi', agent, 'web', True, legacy_sink, {'type': 'generate', 'action': 'chat'}, True, tool_context=ctx)
    assert any(e.get('type') == 'generate' and e.get('content') == '<think>Legacy\n</think>\nHello' for e in legacy_events)
    assert not any(e.get('type') == 'thinking' for e in legacy_events)


@pytest.mark.asyncio
async def test_quick_ask_filters_thinking_and_live_activity_metadata_events():
    emitted: list[tuple[str, dict[str, Any]]] = []
    first_token_calls = 0

    async def fake_emit(ev: str, data: dict[str, Any]) -> None:
        emitted.append((ev, data))

    def on_first_token() -> None:
        nonlocal first_token_calls
        first_token_calls += 1

    class FakeSession:
        id = 'qa-w2-1'
        chat: list[dict[str, Any]] = []

        async def __call__(self, message, agent, *, output, **kwargs):
            await output({'type': 'thinking', 'content': 'Private reasoning'})
            await output({'type': 'thinking_time', 'ms': 800, 'content': 'should-ignore'})
            await output({'type': 'run_steps', 'steps': [{'title': 'Check', 'status': 'in_progress'}], 'content': 'x'})
            await output({'type': 'run_gist', 'gist': 'Checking tests', 'content': 'x'})
            await output({'type': 'run_preview', 'tool_name': 'click_in_window', 'content': 'x'})
            await output({'type': 'generate', 'content': 'Final answer.'})
            await output({
                'type': 'reply_saved',
                'words': 'Final answer.',
                'content': 'Final answer.',
                'timing': {'service_tier': 'priority'},
            })

        async def save(self):
            return None

    fake_agent = SimpleNamespace(id='a1', name='Assistant', llm=None)
    served_tier, err = await qa._run_full_session_turn(
        session=FakeSession(),
        agent=fake_agent,
        message='hello',
        tool_context=None,
        emit=fake_emit,
        timeout=10.0,
        on_first_token=on_first_token,
        user_key='u1',
        agent_name='Assistant',
    )

    assert err is None
    assert served_tier == 'priority'
    assert first_token_calls == 1
    assert emitted == [('chunk', {'content': 'Final answer.'})]


# ---------------------------------------------------------------------------
# 2. Checklist (`run_steps`) SSE events across all 3 paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_tool_cards_emits_run_steps_on_start_and_late_completion():
    agent = Agent(name='Pip', system_prompt='Test', tools=[], llm=LLM(provider='claude-code', model='sonnet', api_key='k'))
    session = Session(agent_id=str(agent.id))
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    show = session._cli_tool_cards(agent, 'web', sink, record_history=True)
    assert show is not None

    # 1) TodoWrite with params on start, same params on done -> emits run_steps once.
    todos = [
        {'content': 'Inspect backend', 'status': 'completed'},
        {'content': 'Wire events', 'status': 'in_progress'},
    ]
    await show({'id': 'c1', 'raw_name': 'TodoWrite', 'name': 'Update to-do list', 'params': {'todos': todos}, 'status': 'started', 'result': ''})
    await show({'id': 'c1', 'raw_name': 'TodoWrite', 'name': 'Update to-do list', 'params': {'todos': todos}, 'status': 'done', 'result': 'ok'})

    # 2) update_plan whose params only arrive on completion (never shown starting).
    plan = [{'step': 'Verify patch', 'status': 'pending'}]
    await show({'id': 'c2', 'raw_name': 'update_plan', 'name': 'Update plan', 'params': {'plan': plan}, 'status': 'done', 'result': 'ok'})

    step_events = [e for e in events if e.get('type') == 'run_steps']
    assert step_events == [
        {
            'type': 'run_steps',
            'steps': [
                {'title': 'Inspect backend', 'status': 'done'},
                {'title': 'Wire events', 'status': 'in_progress'},
            ],
        },
        {
            'type': 'run_steps',
            'steps': [{'title': 'Verify patch', 'status': 'pending'}],
        },
    ]


@pytest.mark.asyncio
async def test_cli_tool_caller_emits_run_steps_and_run_preview(monkeypatch):
    img_url = _png_data_url(640, 360)

    async def fake_call_tools(tool_calls, interface='web'):
        tc = tool_calls[0]
        if tc['name'] == 'click_in_window':
            tools_misc.queue_image(img_url)
            return {
                'type': 'tool_calls_result',
                'result': [{
                    'tool_call_id': tc['tool_call_id'],
                    'success': True,
                    'data': 'Clicked Window 7 "Chrome"',
                    'outcome': {'status': 'success', 'text': 'Clicked Window 7 "Chrome"'},
                }],
            }
        return {
            'type': 'tool_calls_result',
            'result': [{
                'tool_call_id': tc['tool_call_id'],
                'success': True,
                'data': 'updated',
                'outcome': {'status': 'success', 'text': 'updated'},
            }],
        }

    agent = SimpleNamespace(
        id='agent-1',
        name='Pip',
        call_tools=fake_call_tools,
        process_prompt=lambda r: [],
    )
    session = Session(agent_id='agent-1')
    session.id = 'sess-cli-preview'
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    caller = session._cli_tool_caller(agent, 'web', sink, None, [], (), record_history=False)

    # Checklist tool via _cli_tool_caller
    await caller('update_steps', {'steps': [{'title': 'Step 1', 'status': 'in_progress'}]})
    step_events = [e for e in events if e.get('type') == 'run_steps']
    assert step_events == [{'type': 'run_steps', 'steps': [{'title': 'Step 1', 'status': 'in_progress'}]}]

    # Window tool via _cli_tool_caller: start emits click point, completion emits thumbnail + label + point.
    events.clear()
    _text, worked, images = await caller('click_in_window', {'window_id': 7, 'x': 250, 'y': 400, 'normalized': True})
    assert worked is True
    assert images == [img_url]

    previews = [e for e in events if e.get('type') == 'run_preview']
    assert len(previews) == 2
    assert 'image' not in previews[0]
    assert previews[0]['point'] == {'x': 250, 'y': 400, 'normalized': True}
    assert previews[0]['session_id'] == 'sess-cli-preview'

    assert previews[1]['image'].startswith('data:image/jpeg;base64,')
    assert previews[1]['width'] == 640
    assert previews[1]['height'] == 360
    assert previews[1]['window_label'] == 'Chrome'
    assert previews[1]['point'] == {'x': 250, 'y': 400, 'normalized': True}

    # CLI interface (shows_cards=False) emits neither run_steps nor run_preview.
    cli_events: list[dict[str, Any]] = []

    async def cli_sink(ev: Any) -> None:
        if isinstance(ev, dict):
            cli_events.append(ev)

    cli_caller = session._cli_tool_caller(agent, 'cli', cli_sink, None, [], (), record_history=False)
    await cli_caller('update_steps', {'steps': [{'title': 'Hidden', 'status': 'pending'}]})
    await cli_caller('click_in_window', {'window_id': 7, 'x': 10, 'y': 20})
    assert cli_events == []


# ---------------------------------------------------------------------------
# 3 & 4. Native API tool loop: run_steps, run_preview (single thumbnail encode),
#        and RunGistTracker gating / lifecycle / recording
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_native_api_loop_emits_steps_preview_once_and_wires_gist_tracker(monkeypatch):
    img_url = _png_data_url(600, 300)
    thumb_calls: list[str] = []
    real_make_thumb = run_preview_mod.make_thumbnail_data_url

    def spy_make_thumb(url: str, **kwargs: Any):
        thumb_calls.append(url)
        return real_make_thumb(url, **kwargs)

    monkeypatch.setattr(run_preview_mod, 'make_thumbnail_data_url', spy_make_thumb)

    created_trackers: list[Any] = []

    class SpyGistTracker:
        def __init__(self, user_goal: str, agent: Any, emit: Any, **kwargs: Any):
            self.user_goal = user_goal
            self.agent = agent
            self.emit = emit
            self.reasoning: list[str] = []
            self.tools: list[tuple[str, Any, str, str]] = []
            self.schedule_calls = 0
            self.closed = False
            created_trackers.append(self)

        def record_reasoning(self, text: str) -> None:
            self.reasoning.append(text)

        def record_tool(self, name: str, params: Any = None, status: str = 'started', result: str = '') -> None:
            self.tools.append((name, params, status, result))

        def maybe_schedule(self) -> bool:
            self.schedule_calls += 1
            return False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(run_gist_mod, 'RunGistTracker', SpyGistTracker)

    t_steps = Tool(name='update_steps', description='steps', parameters={})
    t_click = Tool(name='click_in_window', description='click', parameters={})
    t_look = Tool(name='look_at_window', description='look', parameters={})
    tool_map = {t.name: t for t in (t_steps, t_click, t_look)}

    round_num = [0]

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwargs):
        round_num[0] += 1
        current_round = round_num[0]

        async def gen():
            r = LLMResponse()
            if current_round == 1:
                r.add_reasoning_chunk('Need to update checklist and click Chrome.')
                r.current_chunk = '<think>Need to update checklist and click Chrome.'
                yield r
                r.end_reasoning()
                r.tool_calls = [
                    {
                        'name': 'update_steps',
                        'tool_call_id': 'tc_steps',
                        'arguments': {'steps': [{'title': 'Click Chrome', 'status': 'in_progress'}]},
                    },
                    {
                        'name': 'click_in_window',
                        'tool_call_id': 'tc_click',
                        'arguments': {'window_id': 9, 'x': 120, 'y': 240, 'normalized': True},
                    },
                    {
                        'name': 'look_at_window',
                        'tool_call_id': 'tc_look',
                        'arguments': {'window_id': 9},
                    },
                ]
                r.current_chunk = '\n</think>\n'
                yield r
            else:
                r.add_chunk('All done.')
                yield r

        return gen()

    async def fake_run_tool(self, tool, params, **kwargs):
        if tool.name == 'look_at_window':
            tools_misc.queue_image(img_url)
            return ToolResult(success=True, data='Window 9 "Docs"')
        if tool.name == 'click_in_window':
            return ToolResult(success=True, data='Clicked Window 9 "Docs"')
        return ToolResult(success=True, data='ok')

    async def no_save(self):
        return None

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda n: tool_map.get(n)))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    agent = Agent(
        name='Assistant',
        llm=LLM(provider='anthropic', base_url='https://api.anthropic.com/v1', api_key='test', model='claude-opus-5-5'),
        system_prompt='Test',
        tools=[t_steps, t_click, t_look],
    )
    session = Session(agent_id=str(agent.id))
    session.id = 'sess-native-1'
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    chat_runs._RUNS.clear()
    run = chat_runs.start_run('u1', str(agent.id), session.id)
    run_tok = chat_runs.current_run.set(run)
    try:
        await session('Click Chrome and verify', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True)
    finally:
        chat_runs.current_run.reset(run_tok)
        chat_runs._RUNS.clear()

    # Checklist emitted
    assert [e for e in events if e.get('type') == 'run_steps'] == [
        {'type': 'run_steps', 'steps': [{'title': 'Click Chrome', 'status': 'in_progress'}]}
    ]

    # Preview emitted on start (click point) and completion (thumbnail encoded ONCE!)
    previews = [e for e in events if e.get('type') == 'run_preview']
    assert len(thumb_calls) == 1
    assert any(p.get('point') == {'x': 120, 'y': 240, 'normalized': True} and 'image' not in p for p in previews)
    with_img = [p for p in previews if 'image' in p]
    assert len(with_img) == 1
    assert with_img[0]['window_label'] == 'Docs'
    assert with_img[0]['width'] == 600
    assert with_img[0]['height'] == 300

    # Gist tracker instantiated, recorded reasoning + tool starts/completions, emitted run_gist, and closed
    assert len(created_trackers) == 1
    tracker = created_trackers[0]
    assert tracker.user_goal == 'Click Chrome and verify'
    assert tracker.reasoning == ['Need to update checklist and click Chrome.']
    assert ('click_in_window', {'window_id': 9, 'x': 120, 'y': 240, 'normalized': True}, 'started', '') in tracker.tools
    assert any(t[0] == 'look_at_window' and t[2] == 'done' for t in tracker.tools)
    assert tracker.schedule_calls >= 4
    assert tracker.closed is True

    # Verify emit callback produces {'type': 'run_gist', 'gist': ...}
    await tracker.emit('Checking browser window')
    assert {'type': 'run_gist', 'gist': 'Checking browser window'} in events


@pytest.mark.asyncio
async def test_gist_tracker_gating_and_close_on_exception(monkeypatch):
    created: list[Any] = []

    class SpyGistTracker:
        def __init__(self, user_goal: str, agent: Any, emit: Any, **kwargs: Any):
            self.closed = False
            created.append(self)

        def record_reasoning(self, text: str) -> None:
            pass

        def record_tool(self, name: str, params: Any = None, status: str = 'started', result: str = '') -> None:
            pass

        def maybe_schedule(self) -> bool:
            return False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(run_gist_mod, 'RunGistTracker', SpyGistTracker)

    async def no_save(self):
        return None

    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    async def ok_generate(llm, prompt, stream=False, tools=None, **kwargs):
        r = LLMResponse()
        r.add_chunk('ok')
        if stream:
            async def gen():
                yield r
            return gen()
        return r

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(ok_generate))
    agent = Agent(
        name='Assistant',
        llm=LLM(provider='anthropic', base_url='https://api.anthropic.com/v1', api_key='test', model='claude-opus-5-5'),
        system_prompt='Test',
        tools=[],
    )

    async def async_sink(ev: Any) -> None:
        pass

    # Not created when stream=False
    s1 = Session(agent_id=str(agent.id))
    await s1('hi', agent, 'web', False, async_sink, {'type': 'generate', 'action': 'chat'}, False)
    assert created == []

    # Not created when interface='task' or session.task_id is set
    s2 = Session(agent_id=str(agent.id), task_id='task-123')
    await s2('hi', agent, 'web', True, async_sink, {'type': 'generate', 'action': 'chat'}, False)
    assert created == []

    s3 = Session(agent_id=str(agent.id))
    await s3('hi', agent, 'task', True, async_sink, {'type': 'generate', 'action': 'chat'}, False)
    assert created == []

    # Not created when interface='cli'
    s4 = Session(agent_id=str(agent.id))
    await s4('hi', agent, 'cli', True, lambda *a, **k: None, None, False)
    assert created == []

    # Not created for interface='web' when no live chat_runs.current_run is active (REST API / Quick Ask / call_agent)
    s_no_run = Session(agent_id=str(agent.id))
    await s_no_run('hi', agent, 'web', True, async_sink, {'type': 'generate', 'action': 'chat'}, False)
    assert created == []

    # Not created when emit_gists=False even with an active chat_runs.current_run
    chat_runs._RUNS.clear()
    s_muted = Session(agent_id=str(agent.id))
    s_muted.id = 'sess-muted'
    run_muted = chat_runs.start_run('u1', str(agent.id), s_muted.id)
    tok_muted = chat_runs.current_run.set(run_muted)
    try:
        await s_muted('hi', agent, 'web', True, async_sink, {'type': 'generate', 'action': 'chat'}, False, emit_gists=False)
    finally:
        chat_runs.current_run.reset(tok_muted)
        chat_runs._RUNS.clear()
    assert created == []

    # Created for ws and closed even when provider raises
    async def failing_generate(llm, prompt, stream=False, tools=None, **kwargs):
        raise RuntimeError('boom')

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(failing_generate))
    s5 = Session(agent_id=str(agent.id))
    await s5('hi', agent, 'ws', True, async_sink, {'type': 'generate', 'action': 'chat'}, False)
    assert len(created) == 1
    assert created[0].closed is True


@pytest.mark.asyncio
async def test_cli_harness_wires_gist_tracker_for_reasoning_and_tool_cards(tmp_path, monkeypatch):
    created: list[Any] = []

    class SpyGistTracker:
        def __init__(self, user_goal: str, agent: Any, emit: Any, **kwargs: Any):
            self.user_goal = user_goal
            self.reasoning: list[str] = []
            self.tools: list[tuple[str, Any, str, str]] = []
            self.schedule_calls = 0
            self.closed = False
            created.append(self)

        def record_reasoning(self, text: str) -> None:
            self.reasoning.append(text)

        def record_tool(self, name: str, params: Any = None, status: str = 'started', result: str = '') -> None:
            self.tools.append((name, params, status, result))

        def maybe_schedule(self) -> bool:
            self.schedule_calls += 1
            return False

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(run_gist_mod, 'RunGistTracker', SpyGistTracker)
    _make_fake_claude(
        tmp_path,
        monkeypatch,
        [
            {'type': 'system', 'subtype': 'init', 'session_id': 's-w2-gist'},
            {
                'type': 'stream_event',
                'event': {
                    'type': 'content_block_delta',
                    'delta': {'type': 'thinking_delta', 'thinking': 'Inspecting workspace files.'},
                },
            },
            {
                'type': 'assistant',
                'message': {
                    'content': [
                        {
                            'type': 'tool_use',
                            'id': 'tu-todo',
                            'name': 'TodoWrite',
                            'input': {'todos': [{'content': 'Run checks', 'status': 'in_progress'}]},
                        }
                    ]
                },
            },
            {
                'type': 'user',
                'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'tu-todo', 'content': 'saved'}]},
            },
            {
                'type': 'stream_event',
                'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Done.'}},
            },
            {'type': 'result', 'subtype': 'success', 'result': 'Done.', 'session_id': 's-w2-gist'},
        ],
        name='fake_claude_gist.py',
    )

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
    session.id = 'sess-cli-gist'
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    ctx = ToolExecutionContext(
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        folders=(Folder(str(tmp_path), WRITE, 'work', True),),
    )
    chat_runs._RUNS.clear()
    run = chat_runs.start_run('u1', str(agent.id), session.id)
    run_tok = chat_runs.current_run.set(run)
    try:
        await session('Check repo', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True, tool_context=ctx)
    finally:
        chat_runs.current_run.reset(run_tok)
        chat_runs._RUNS.clear()

    assert [e for e in events if e.get('type') == 'run_steps'] == [
        {'type': 'run_steps', 'steps': [{'title': 'Run checks', 'status': 'in_progress'}]}
    ]
    assert len(created) == 1
    tracker = created[0]
    assert tracker.reasoning == ['Inspecting workspace files.']
    assert any(t[2] == 'started' for t in tracker.tools)
    assert any(t[2] == 'done' for t in tracker.tools)
    assert tracker.closed is True


# ---------------------------------------------------------------------------
# 5. Live run replay & coalescing (`cognitrix/sessions/runs.py`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_run_merges_adjacent_thinking_separately_from_generate():
    chat_runs._RUNS.clear()
    try:
        run = chat_runs.start_run('u1', 'a1', 's-think')
        seen_live: list[dict[str, Any]] = []

        async def _follow():
            async for ev in run.follow(idle_timeout=0.05):
                if ev is chat_runs.IDLE:
                    continue
                seen_live.append(ev)

        task = asyncio.create_task(_follow())
        await asyncio.sleep(0.01)

        run.record({'type': 'thinking', 'content': 'Step 1. ', 'session_id': 's-think'})
        await asyncio.sleep(0.01)
        run.record({'type': 'thinking', 'content': 'Step 2.', 'session_id': 's-think'})
        await asyncio.sleep(0.01)
        run.record({'type': 'generate', 'content': 'Hello ', 'session_id': 's-think'})
        await asyncio.sleep(0.01)
        run.record({'type': 'generate', 'content': 'world', 'session_id': 's-think'})
        await asyncio.sleep(0.01)
        run.record({'type': 'thinking', 'content': 'Double check', 'session_id': 's-think'})
        run.finish({'type': 'turn_complete', 'content': '', 'session_id': 's-think'})

        await asyncio.wait_for(task, timeout=2.0)

        # Stored events merged per contiguous type without merging thinking into generate.
        assert [(e['type'], e.get('content')) for e in run.events] == [
            ('thinking', 'Step 1. Step 2.'),
            ('generate', 'Hello world'),
            ('thinking', 'Double check'),
            ('turn_complete', ''),
        ]

        # Live follower saw incremental deltas in order.
        live_thinking = ''.join(e['content'] for e in seen_live if e['type'] == 'thinking')
        live_gen = ''.join(e['content'] for e in seen_live if e['type'] == 'generate')
        assert live_thinking == 'Step 1. Step 2.Double check'
        assert live_gen == 'Hello world'
        assert seen_live[-1]['type'] == 'turn_complete'

        # Reattaching follower gets merged single events per run segment.
        replayed = [ev async for ev in run.follow(idle_timeout=0.05) if ev is not chat_runs.IDLE]
        assert [(e['type'], e.get('content')) for e in replayed] == [
            ('thinking', 'Step 1. Step 2.'),
            ('generate', 'Hello world'),
            ('thinking', 'Double check'),
            ('turn_complete', ''),
        ]
    finally:
        chat_runs._RUNS.clear()


@pytest.mark.asyncio
async def test_chat_run_coalesces_singletons_and_keeps_card_deltas_and_seqs_consistent():
    chat_runs._RUNS.clear()
    try:
        run = chat_runs.start_run('u1', 'a1', 's-coalesce')
        live_seen: list[dict[str, Any]] = []

        async def _follow():
            async for ev in run.follow(idle_timeout=0.05):
                if ev is chat_runs.IDLE:
                    continue
                live_seen.append(ev)

        task = asyncio.create_task(_follow())
        await asyncio.sleep(0.01)

        run.record({'type': 'run_steps', 'steps': [{'title': 'A', 'status': 'in_progress'}], 'session_id': 's-coalesce'})
        run.record({'type': 'card_delta', 'tool_call_id': 'tc1', 'card': {'title': 'Card 1'}, 'session_id': 's-coalesce'})
        run.record({'type': 'run_gist', 'gist': 'Reading files', 'session_id': 's-coalesce'})
        run.record({'type': 'generate', 'content': 'Working...', 'session_id': 's-coalesce'})
        await asyncio.sleep(0.01)

        # Update run_steps and run_gist after interleaved events
        run.record({'type': 'run_steps', 'steps': [{'title': 'A', 'status': 'done'}], 'session_id': 's-coalesce'})
        run.record({'type': 'run_gist', 'gist': 'Running tests', 'session_id': 's-coalesce'})
        assert len(run.events) == len(run._event_recorded_at) == len(run._event_seqs)
        assert run._event_seqs == sorted(run._event_seqs)
        assert len(set(run._event_seqs)) == len(run._event_seqs)
        assert run._card_delta_indices == {'tc1': 0}
        assert run.events[run._singleton_indices['run_steps']]['type'] == 'run_steps'
        assert run.events[run._singleton_indices['run_gist']]['type'] == 'run_gist'

        # Complete tc1 card_delta -> shifts singleton indices cleanly
        run.record({'type': 'tool', 'status': 'completed', 'tool_call_id': 'tc1', 'tool_name': 'Show Card', 'session_id': 's-coalesce'})
        assert run._card_delta_indices == {}
        assert run.events[run._singleton_indices['run_steps']]['steps'] == [{'title': 'A', 'status': 'done'}]
        assert run.events[run._singleton_indices['run_gist']]['gist'] == 'Running tests'
        assert len([e for e in run.events if e['type'] == 'run_steps']) == 1
        assert len([e for e in run.events if e['type'] == 'run_gist']) == 1

        # Further run_steps update after card_delta removal still removes the right index
        run.record({'type': 'run_steps', 'steps': [{'title': 'B', 'status': 'done'}], 'session_id': 's-coalesce'})
        assert len([e for e in run.events if e['type'] == 'run_steps']) == 1
        assert run.events[run._singleton_indices['run_steps']]['steps'] == [{'title': 'B', 'status': 'done'}]
        assert len(run.events) == len(run._event_recorded_at) == len(run._event_seqs)
        assert run._event_seqs == sorted(run._event_seqs)

        run.finish({'type': 'turn_complete', 'content': '', 'session_id': 's-coalesce'})
        await asyncio.wait_for(task, timeout=2.0)

        # Live follower saw the updated gist and steps too
        assert any(e.get('type') == 'run_gist' and e.get('gist') == 'Running tests' for e in live_seen)
        assert any(e.get('type') == 'run_steps' and e.get('steps') == [{'title': 'B', 'status': 'done'}] for e in live_seen)

        # Reattaching follower only gets the latest run_steps and run_gist
        replayed = [ev async for ev in run.follow(idle_timeout=0.05) if ev is not chat_runs.IDLE]
        assert [e['steps'] for e in replayed if e['type'] == 'run_steps'] == [[{'title': 'B', 'status': 'done'}]]
        assert [e['gist'] for e in replayed if e['type'] == 'run_gist'] == ['Running tests']
    finally:
        chat_runs._RUNS.clear()


@pytest.mark.asyncio
async def test_chat_run_coalesces_run_preview_and_carries_over_image_dimensions():
    chat_runs._RUNS.clear()
    try:
        run = chat_runs.start_run('u1', 'a1', 's-prev')
        ev1 = {
            'type': 'run_preview',
            'tool_name': 'look_at_window',
            'window_label': 'Chrome',
            'image': 'data:image/jpeg;base64,AAA',
            'width': 480,
            'height': 270,
            'session_id': 's-prev',
        }
        run.record(ev1)

        ev2 = {
            'type': 'run_preview',
            'tool_name': 'click_in_window',
            'window_label': 'Chrome',
            'point': {'x': 100, 'y': 200, 'normalized': True},
            'session_id': 's-prev',
        }
        run.record(ev2)

        # Caller dict is not mutated
        assert 'image' not in ev2

        previews = [e for e in run.events if e['type'] == 'run_preview']
        assert len(previews) == 1
        assert previews[0]['tool_name'] == 'click_in_window'
        assert previews[0]['point'] == {'x': 100, 'y': 200, 'normalized': True}
        assert previews[0]['image'] == 'data:image/jpeg;base64,AAA'
        assert previews[0]['width'] == 480
        assert previews[0]['height'] == 270

        # A second point-only update still carries over the image
        run.record({
            'type': 'run_preview',
            'tool_name': 'click_in_window',
            'point': {'x': 300, 'y': 400, 'normalized': True},
            'session_id': 's-prev',
        })
        previews = [e for e in run.events if e['type'] == 'run_preview']
        assert len(previews) == 1
        assert previews[0]['image'] == 'data:image/jpeg;base64,AAA'
        assert previews[0]['width'] == 480
        assert previews[0]['height'] == 270
        assert previews[0]['point'] == {'x': 300, 'y': 400, 'normalized': True}

        # A new screenshot replaces image and dimensions
        run.record({
            'type': 'run_preview',
            'tool_name': 'look_at_window',
            'image': 'data:image/jpeg;base64,BBB',
            'width': 320,
            'height': 180,
            'session_id': 's-prev',
        })
        previews = [e for e in run.events if e['type'] == 'run_preview']
        assert len(previews) == 1
        assert previews[0]['image'] == 'data:image/jpeg;base64,BBB'
        assert previews[0]['width'] == 320
        assert previews[0]['height'] == 180
        assert 'point' not in previews[0]
    finally:
        chat_runs._RUNS.clear()


@pytest.mark.asyncio
async def test_task_executor_drops_dedicated_thinking_and_live_activity_events(monkeypatch):
    from cognitrix.tasks import executor as executor_mod
    from cognitrix.tasks.runtime import AgentRuntimeSnapshot, LLMRuntimeSnapshot

    class FakeSession:
        def __init__(self, **_kwargs):
            self.id = 'task-sess-w2'

        async def __call__(self, _prompt, _agent, **kwargs):
            out = kwargs['output']
            await out({'type': 'thinking', 'content': 'Private CLI thought'})
            await out({'type': 'thinking_time', 'ms': 420, 'content': 'ignored'})
            await out({'type': 'run_steps', 'steps': [{'title': 'Step', 'status': 'in_progress'}], 'content': 'ignored'})
            await out({'type': 'run_gist', 'gist': 'Working', 'content': 'ignored'})
            await out({'type': 'run_preview', 'tool_name': 'click_in_window', 'content': 'ignored'})
            await out({'type': 'status', 'content': 'Running tool'})
            await out({'type': 'reply_saved', 'words': 'Public result', 'content': 'Public result'})
            await out({'type': None, 'content': 'Public result'})

    class RecordingEmitter:
        def __init__(self):
            self.deltas: list[str] = []

        async def flush_text(self, **_kwargs):
            pass

        async def text_delta(self, **kwargs):
            self.deltas.append(kwargs['content'])

        async def emit(self, *_args, **_kwargs):
            pass

    emitter = RecordingEmitter()
    monkeypatch.setattr(executor_mod, 'Session', FakeSession)
    monkeypatch.setattr(
        executor_mod,
        'instantiate_runtime',
        lambda *_args, **_kwargs: SimpleNamespace(name='Worker'),
    )

    snapshot = AgentRuntimeSnapshot(
        agent_id='a1',
        name='Worker',
        system_prompt='Prompt',
        llm=LLMRuntimeSnapshot(provider='claude-code', model='sonnet'),
    )
    result = await executor_mod.TaskStepExecutor(snapshot, emitter=emitter).execute('run task')
    assert result.text == 'Public result'
    assert emitter.deltas == ['Public result']


@pytest.mark.asyncio
async def test_agents_generate_and_openai_compat_drop_thinking_and_live_activity_events(monkeypatch):
    import json

    from cognitrix.api.routes import agents as agents_routes
    from cognitrix.api.routes import openai_compat as shim
    from cognitrix.common.security import AuthContext

    agent = SimpleNamespace(id='a1', name='Pip', owner_id='u1', llm=None)
    ctx = AuthContext(user=SimpleNamespace(id='u1'), api_key=None)

    class FakeSession:
        def __init__(self, agent_id=None, **_kwargs):
            self.agent_id = agent_id
            self.id = 'sess-api-w2'
            self.chat = []
            self.last_turn_error = None

        async def __call__(self, *_args, output=None, **_kwargs):
            await output({'type': 'thinking', 'content': 'Secret reasoning'})
            await output({'type': 'thinking_time', 'ms': 300, 'content': 'ignored'})
            await output({'type': 'run_steps', 'steps': [], 'content': 'ignored'})
            await output({'type': 'run_gist', 'gist': 'Doing work', 'content': 'ignored'})
            await output({'type': 'run_preview', 'tool_name': 'open_app', 'content': 'ignored'})
            await output({'type': 'status', 'content': 'Status line'})
            await output({'type': None, 'content': 'Clean answer.'})
            await output({'type': 'reply_saved', 'words': 'Clean answer.', 'timing': {'service_tier': 'priority'}})

        async def save(self):
            return None

    async def _vis_agent(_aid, _ctx):
        return agent

    async def _res_gen(_agent, _sid, _ctx):
        return SimpleNamespace(user_id='u1', session_id='sess-api-w2', agent_id='a1'), FakeSession()

    monkeypatch.setattr(agents_routes, '_visible_agent_or_404', _vis_agent)
    monkeypatch.setattr(agents_routes, '_resolve_generate_session', _res_gen)

    blocking = await agents_routes.generate('a1', agents_routes.GenerateRequest(message='hi'), ctx)
    assert blocking == {'reply': 'Clean answer.', 'session_id': 'sess-api-w2', 'service_tier': 'priority'}

    sse_resp = await agents_routes.generate('a1', agents_routes.GenerateRequest(message='hi', stream=True), ctx)
    sse_events = [item async for item in sse_resp.body_iterator]
    chunks = [json.loads(e['data'])['content'] for e in sse_events if e.get('event') == 'chunk']
    done = [json.loads(e['data']) for e in sse_events if e.get('event') == 'done']
    assert chunks == ['Clean answer.']
    assert done == [{'session_id': 'sess-api-w2', 'service_tier': 'priority'}]

    async def _res_compat(_model, _ctx):
        return agent

    monkeypatch.setattr(shim, '_resolve_agent', _res_compat)
    monkeypatch.setattr(shim, 'Session', FakeSession)

    compat_blocking = await shim.chat_completions(
        shim.ChatCompletionRequest(model='Pip', messages=[shim.ChatMessage(role='user', content='hi')]),
        ctx,
    )
    assert compat_blocking['choices'][0]['message']['content'] == 'Clean answer.'

    compat_stream = await shim.chat_completions(
        shim.ChatCompletionRequest(model='Pip', messages=[shim.ChatMessage(role='user', content='hi')], stream=True),
        ctx,
    )
    stream_lines = [line async for line in compat_stream.body_iterator]
    stream_text = ''.join(stream_lines)
    assert 'Secret reasoning' not in stream_text
    assert 'Clean answer.' in stream_text


# ---------------------------------------------------------------------------
# 6. PR #391 audit regression tests (C1, H1, H2, H3/M3, H5, M1, L1, L2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c1_saved_reply_event_plain_flag_and_embedded_reasoning_guard(monkeypatch):
    from cognitrix.sessions.base import _saved_reply_event

    assert _saved_reply_event({'content': 'Hello', 'words_only': True})['plain'] is True
    assert _saved_reply_event({'content': 'Hello', 'reasoning': 'Thought'})['plain'] is True
    assert _saved_reply_event({'content': '<think>x</think>Hello'})['plain'] is False
    ev_tier = _saved_reply_event({'content': '<think>x</think>Hello'}, service_tier='priority')
    assert ev_tier['plain'] is False
    assert ev_tier['service_tier'] == 'priority'

    async def no_save(self):
        return None

    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    # Embedded-reasoning turn without service_tier must NOT emit reply_saved
    async def fake_embedded(llm, prompt, stream=False, tools=None, **kwargs):
        async def gen():
            r = LLMResponse()
            r.thinking_embedded = True
            r.add_chunk('<think>Internal</think>Visible')
            yield r

        return gen()

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_embedded))
    agent = Agent(
        name='Pip',
        system_prompt='Test',
        tools=[],
        llm=LLM(provider='openai', api_key='k', model='gpt-5'),
    )
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    s1 = Session(agent_id=str(agent.id))
    await s1('hi', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True)
    assert [e for e in events if e.get('type') == 'reply_saved'] == []

    # Embedded-reasoning turn WITH service_tier emits reply_saved with plain=False
    async def fake_embedded_tiered(llm, prompt, stream=False, tools=None, **kwargs):
        async def gen():
            r = LLMResponse()
            r.thinking_embedded = True
            r.timing = {'service_tier': 'priority'}
            r.add_chunk('<think>Internal</think>Visible')
            yield r

        return gen()

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_embedded_tiered))
    events.clear()
    s2 = Session(agent_id=str(agent.id))
    await s2('hi', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True)
    saved = [e for e in events if e.get('type') == 'reply_saved']
    assert len(saved) == 1
    assert saved[0]['plain'] is False
    assert saved[0]['service_tier'] == 'priority'


@pytest.mark.asyncio
async def test_h1_non_answer_collectors_drop_thinking_and_status(monkeypatch):
    from cognitrix.agents.base import AgentManager
    from cognitrix.models import Message
    from cognitrix.swarms import service as swarm_service

    # 1. Quick Ask _run_full_session_turn forwards 'status' as a dedicated SSE event,
    # drops 'thinking', and keeps both out of 'chunk' answer text while preserving 'card_delta'
    emitted_qa: list[tuple[str, dict[str, Any]]] = []

    async def qa_emit(ev: str, data: dict[str, Any]) -> None:
        emitted_qa.append((ev, data))

    class FakeQASession:
        id = 'qa-h1'
        chat: list[dict[str, Any]] = []

        async def __call__(self, message, agent, *, output, **kwargs):
            await output({'type': 'status', 'content': 'Running bash...'})
            await output({'type': 'thinking', 'content': 'Private thoughts'})
            await output({'type': 'card_delta', 'tool_call_id': 'tc1', 'card': {'title': 'Card'}})
            await output({'type': 'generate', 'content': 'Clean QA reply.'})

        async def save(self):
            return None

    _tier, err = await qa._run_full_session_turn(
        session=FakeQASession(),
        agent=SimpleNamespace(id='a1', name='Assistant', llm=None),
        message='hi',
        tool_context=None,
        emit=qa_emit,
        timeout=10.0,
        on_first_token=lambda: None,
        user_key='u1',
        agent_name='Assistant',
    )
    assert err is None
    emitted_types = [ev for ev, _ in emitted_qa]
    assert emitted_types == ['status', 'card_delta', 'chunk']
    assert 'thinking' not in emitted_types
    assert emitted_qa[0][1] == {'content': 'Running bash...', 'session_id': 'qa-h1'}
    assert emitted_qa[2][1] == {'content': 'Clean QA reply.'}

    # 2. AgentManager.process_message skips NON_ANSWER_STREAM_TYPES
    class FakeMsgSession:
        async def __call__(self, message, agent, interface, stream, output, wsquery):
            await output({'type': 'thinking', 'content': 'Secret reasoning'})
            await output({'type': 'status', 'content': 'Working...'})
            await output({'type': 'run_gist', 'gist': 'Doing work', 'content': 'ignored'})
            await output({'type': 'start_task', 'content': 'Real reply'})

    fake_llm = LLM(provider='openai', api_key='k', model='gpt-5')
    monkeypatch.setattr(LLM, 'load_llm', staticmethod(lambda _p: fake_llm))
    ag = Agent(name='Helper', system_prompt='Test', tools=[], llm=fake_llm)
    resp = await AgentManager(ag).process_message(
        Message(sender='Lead', receiver='Helper', content='ping'),
        FakeMsgSession(),
    )
    assert resp.llm_response == 'Real reply'

    # 3. tools/misc.call_agent skips NON_ANSWER_STREAM_TYPES in chunks while still recording to ChatRun
    class FakeHelperSession:
        id = 'helper-sess-1'

        def __init__(self, **_kwargs):
            self.chat = []
            self.started_by = {}

        async def __call__(self, task, agent, interface, stream, output, wsquery, **kwargs):
            await output({'type': 'thinking', 'content': 'Helper private thought'})
            await output({'type': 'status', 'content': 'Helper status'})
            await output({'type': 'generate', 'content': 'Helper final answer'})

    target_agent = SimpleNamespace(
        id='target-1',
        name='Reviewer',
        owner_id='u1',
        llm=fake_llm,
        code_on_my_computer=False,
    )
    async def fake_find_visible_agent(_user_id, *, name=None, **_kw):
        return target_agent if name == 'Reviewer' else None

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', fake_find_visible_agent)
    monkeypatch.setattr('cognitrix.tools.misc.current_execution_context', lambda: ToolExecutionContext(user_id='u1'))

    async def fake_helper_chat(*_a, **_kw):
        return FakeHelperSession()

    monkeypatch.setattr('cognitrix.tools.misc._helper_chat', fake_helper_chat)
    chat_runs._RUNS.clear()
    recorded_events: list[dict[str, Any]] = []
    orig_start_run = chat_runs.start_run

    def spy_start_run(*a, **kw):
        r = orig_start_run(*a, **kw)
        orig_rec = r.record

        def rec(ev):
            recorded_events.append(ev)
            orig_rec(ev)

        r.record = rec
        return r

    monkeypatch.setattr(chat_runs, 'start_run', spy_start_run)
    try:
        out_res = await tools_misc.call_agent.run(name='Reviewer', task='Check this')
    finally:
        chat_runs._RUNS.clear()
    out_text = str(getattr(out_res, 'content', out_res))
    assert 'Helper final answer' in out_text
    assert 'Helper private thought' not in out_text
    assert 'Helper status' not in out_text
    # Live UI run still recorded thinking/status events before capture filtered them
    assert any(e.get('type') == 'thinking' for e in recorded_events)
    assert any(e.get('type') == 'status' for e in recorded_events)

    # 4. swarms/service._run_inline skips NON_ANSWER_STREAM_TYPES so thinking-only workers don't pollute chunks
    ended_calls: list[tuple[str, str, str, str]] = []

    async def fake_worker_turn_ended(swarm_id, worker_name, status, text):
        ended_calls.append((swarm_id, worker_name, status, text))

    async def fake_refresh_rules(*_a, **_kw):
        return None

    class FakeInlineSession:
        def __init__(self, **_kwargs):
            self.id = 'inline-sess-1'
            self.chat = [{'role': 'assistant', 'type': 'text', 'content': 'History fallback'}]
            self.last_turn_error = None

        async def __call__(self, _text, _agent, _iface, _stream, output, _wsquery, **_kw):
            await output({'type': 'thinking', 'content': 'Inline private thought'})
            await output({'type': 'status', 'content': 'Inline status'})
            await output({'type': 'run_gist', 'gist': 'Doing work', 'content': 'ignored'})

    monkeypatch.setattr(swarm_service, '_worker_turn_ended', fake_worker_turn_ended)
    monkeypatch.setattr(swarm_service, '_counter', lambda *_a, **_kw: (lambda *_x, **_y: None))
    monkeypatch.setattr(swarm_service, '_refresh_rules', fake_refresh_rules)
    monkeypatch.setattr(swarm_service, '_launch', lambda _live, _w, a: (a, None, '', None))
    monkeypatch.setattr(swarm_service, '_set_override', lambda *_a, **_kw: None)
    monkeypatch.setattr(swarm_service, '_set_worker_limits', lambda *_a, **_kw: None)
    monkeypatch.setattr(swarm_service, '_time_note', lambda *_a, **_kw: None)
    monkeypatch.setattr('cognitrix.sessions.base.Session', FakeInlineSession)

    live_obj = SimpleNamespace(
        lead=ag,
        ctx=ToolExecutionContext(user_id='u1'),
        rules={},
        texts={},
        inboxes={},
        worked={},
        runs={},
        deadline=0.0,
        tokens={},
        on_usage=None,
    )
    swarm_obj = SimpleNamespace(id='sw-1', user_id='u1', caller_limit=None, folder='')
    worker_obj = SimpleNamespace(
        id='w-1',
        name='worker-a',
        role='Analyst',
        persona='',
        temporary=False,
        tools='',
        kind='',
        may_edit=False,
        effort=None,
        max_tokens=0,
    )
    await swarm_service._run_inline(live_obj, swarm_obj, worker_obj, 'do job')
    assert ended_calls == [('sw-1', 'worker-a', 'complete', '')]
    assert 'worker-a' in live_obj.worked
    assert all('Inline private thought' not in str(m) for m in live_obj.worked['worker-a'])


@pytest.mark.asyncio
async def test_h2_and_l2_gemini_normalized_preview_and_last_successful_image_pairing(monkeypatch):
    img_url = _png_data_url(640, 360)
    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(fn, *args, **kwargs):
        to_thread_calls.append(getattr(fn, '__name__', str(fn)))
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, 'to_thread', spy_to_thread)

    t_look = Tool(name='look_at_window', description='look', parameters={})
    t_click = Tool(name='click_in_window', description='click', parameters={})
    tool_map = {t.name: t for t in (t_look, t_click)}
    round_num = [0]

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwargs):
        round_num[0] += 1
        cur = round_num[0]

        async def gen():
            r = LLMResponse()
            if cur == 1:
                r.tool_calls = [
                    {
                        'name': 'look_at_window',
                        'tool_call_id': 'tc_look',
                        'arguments': {'window_id': 3},
                    },
                    {
                        'name': 'click_in_window',
                        'tool_call_id': 'tc_click',
                        'arguments': {'window_id': 9, 'x': 500, 'y': 250},
                    },
                ]
                yield r
            else:
                r.add_chunk('Done.')
                yield r

        return gen()

    async def fake_run_tool(self, tool, params, **kwargs):
        if tool.name == 'look_at_window':
            tools_misc.queue_image(img_url)
            return ToolResult(success=True, data="Window 3 'Browser'")
        # Second preview tool fails without screenshot
        return ToolResult(success=False, data='Window 9 not found')

    async def no_save(self):
        return None

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda n: tool_map.get(n)))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    agent = Agent(
        name='Gem',
        llm=LLM(provider='google', api_key='test', model='gemini-2.5-pro'),
        system_prompt='Test',
        tools=[t_look, t_click],
    )
    session = Session(agent_id=str(agent.id))
    session.id = 'sess-gem-1'
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    await session('Click button', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True)

    previews = [e for e in events if e.get('type') == 'run_preview']
    # Start preview for Gemini click_in_window has normalized=True even without 'normalized' param or screenshot
    start_clicks = [p for p in previews if p.get('tool_name') == 'click_in_window' and 'image' not in p]
    assert len(start_clicks) >= 1
    assert all(p['point'] == {'x': 500, 'y': 250, 'normalized': True} for p in start_clicks)

    # L2: round_images attached to the last SUCCESSFUL preview tool (look_at_window on Window 3), NOT failed Window 9
    with_img = [p for p in previews if 'image' in p]
    assert len(with_img) == 1
    assert with_img[0]['tool_name'] == 'look_at_window'
    assert with_img[0]['window_id'] == 3
    assert with_img[0]['window_label'] == 'Browser'

    # L1: thumbnailing was offloaded via asyncio.to_thread
    assert 'build_preview_event' in to_thread_calls


@pytest.mark.asyncio
async def test_h3_group_chat_parallel_hold_disables_gists_and_aclose_awaited(monkeypatch):
    from cognitrix.teams import group_chat

    created: list[Any] = []
    aclose_called = [False]

    class SpyAsyncGistTracker:
        def __init__(self, user_goal: str, agent: Any, emit: Any, **kwargs: Any):
            created.append(self)

        def record_reasoning(self, text: str) -> None:
            pass

        def record_tool(self, name: str, params: Any = None, status: str = 'started', result: str = '') -> None:
            pass

        def maybe_schedule(self) -> bool:
            return False

        def close(self) -> None:
            pass

        async def aclose(self) -> None:
            aclose_called[0] = True

    monkeypatch.setattr(run_gist_mod, 'RunGistTracker', SpyAsyncGistTracker)

    async def no_save(self):
        return None

    async def ok_generate(llm, prompt, stream=False, tools=None, **kwargs):
        async def gen():
            r = LLMResponse()
            r.add_chunk('hello')
            yield r

        return gen()

    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)
    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(ok_generate))

    a1 = Agent(id='a1', name='Alice', system_prompt='A', tools=[], llm=LLM(provider='openai', api_key='k', model='gpt-5'))
    a2 = Agent(id='a2', name='Bob', system_prompt='B', tools=[], llm=LLM(provider='openai', api_key='k', model='gpt-5'))
    team = SimpleNamespace(id='t1', name='Team', leader_id='a1', description='')
    shared = Session(id='team-sess-1', team_id='t1', user_id='u1', chat=[{'role': 'User', 'content': '@all hi'}])

    emitted: list[dict[str, Any]] = []

    async def emit(ev: dict[str, Any]) -> None:
        emitted.append(ev)

    async def run_agent(agent, scratch, trigger, out):
        await scratch(
            trigger,
            agent,
            interface='web',
            stream=True,
            output=out,
            wsquery={'type': 'generate', 'action': 'chat_message'},
            record_history=True,
            persist_history=False,
            compact_history=False,
            emit_gists=not getattr(out, '_buffered', False),
        )

    chat_runs._RUNS.clear()
    run = chat_runs.start_run('u1', 'team:t1', shared.id)
    tok = chat_runs.current_run.set(run)
    try:
        # Parallel @all turn uses buffered hold -> NO RunGistTracker created
        await group_chat.run_group_turn(shared, team, [a1, a2], '@all hi', emit=emit, run_agent=run_agent)
        assert created == []

        # Direct single-speaker turn (non-buffered) creates tracker and awaits aclose()
        await shared('Direct hi', a1, 'web', True, emit, {'type': 'generate', 'action': 'chat'}, False)
        assert len(created) == 1
        assert aclose_called[0] is True
    finally:
        chat_runs.current_run.reset(tok)
        chat_runs._RUNS.clear()


@pytest.mark.asyncio
async def test_h5_cli_steering_confirm_emits_saved_reply_before_message_delivered():
    from cognitrix.sessions.base import _CliSteering, _ShownText

    agent = Agent(name='Pip', system_prompt='Test', tools=[], llm=LLM(provider='claude-code', model='sonnet', api_key='k'))
    session = Session(agent_id=str(agent.id))
    session.id = 'sess-steer-h5'
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    shown = _ShownText()
    shown.add_reasoning('Weighing option A')
    shown.add_text('Before steer with `<think>` tag.')

    steer = _CliSteering(session, agent, 'web', sink, {'type': 'generate', 'action': 'chat'}, shown)
    msg = chat_runs.InboxMessage(content='Actually do B')
    await steer.confirm([msg])

    kinds = [e.get('type') for e in events]
    assert 'reply_saved' in kinds
    assert 'message_delivered' in kinds
    assert kinds.index('reply_saved') < kinds.index('message_delivered')
    saved_ev = next(e for e in events if e.get('type') == 'reply_saved')
    assert saved_ev['plain'] is True
    assert saved_ev['words'] == 'Before steer with `<think>` tag.'
    assert saved_ev['thinking'] == 'Weighing option A'


@pytest.mark.asyncio
async def test_m1_chat_run_preview_coalescing_window_id_and_label_preservation():
    chat_runs._RUNS.clear()
    try:
        run = chat_runs.start_run('u1', 'a1', 's-m1')
        run.record({
            'type': 'run_preview',
            'tool_name': 'look_at_window',
            'window_id': 3,
            'window_label': 'Chrome - Docs',
            'image': 'data:image/jpeg;base64,WIN3',
            'width': 800,
            'height': 600,
            'session_id': 's-m1',
        })

        # Same window with generic 'Window 3' fallback preserves descriptive label + image
        run.record({
            'type': 'run_preview',
            'tool_name': 'click_in_window',
            'window_id': 3,
            'window_label': 'Window 3',
            'point': {'x': 100, 'y': 200, 'normalized': True},
            'session_id': 's-m1',
        })
        prev = next(e for e in run.events if e['type'] == 'run_preview')
        assert prev['window_id'] == 3
        assert prev['window_label'] == 'Chrome - Docs'
        assert prev['image'] == 'data:image/jpeg;base64,WIN3'
        assert prev['width'] == 800 and prev['height'] == 600

        # Omitted window_id + empty label preserves window_id, descriptive label, and image
        run.record({
            'type': 'run_preview',
            'tool_name': 'click_in_window',
            'point': {'x': 120, 'y': 220, 'normalized': True},
            'session_id': 's-m1',
        })
        prev = next(e for e in run.events if e['type'] == 'run_preview')
        assert prev['window_id'] == 3
        assert prev['window_label'] == 'Chrome - Docs'
        assert prev['image'] == 'data:image/jpeg;base64,WIN3'

        # Different window_id WITHOUT image clears stale image/dimensions and uses new window's label
        run.record({
            'type': 'run_preview',
            'tool_name': 'click_in_window',
            'window_id': 9,
            'window_label': 'Window 9',
            'point': {'x': 50, 'y': 60, 'normalized': False},
            'session_id': 's-m1',
        })
        prev = next(e for e in run.events if e['type'] == 'run_preview')
        assert prev['window_id'] == 9
        assert prev['window_label'] == 'Window 9'
        assert 'image' not in prev
        assert 'width' not in prev
        assert 'height' not in prev
        assert prev['point'] == {'x': 50, 'y': 60, 'normalized': False}
    finally:
        chat_runs._RUNS.clear()


@pytest.mark.asyncio
async def test_preview_images_attributed_to_producing_tool_call(monkeypatch):
    """Codex P2: a batch with look_at_window(window_id=3) followed by a successful
    click_in_window(window_id=9, observe=False) must keep window 3's screenshot
    on window 3 and never publish it under window 9 with window 9's click point.
    Likewise, an image queued by a non-preview tool must not leak onto a later
    observe=False window call, and two image-producing window calls each keep
    their own image."""
    img_win3 = _png_data_url(640, 360)
    img_win9 = _png_data_url(800, 400)
    img_artifact = _png_data_url(500, 500)

    t_look = Tool(name='look_at_window', description='look', parameters={})
    t_click = Tool(name='click_in_window', description='click', parameters={})
    t_check = Tool(name='check_artifact', description='check', parameters={})
    tool_map = {t.name: t for t in (t_look, t_click, t_check)}

    from cognitrix.agents.base import AgentManager
    from cognitrix.safety.approval_gate import ApprovalResult

    async def always_approve(tool_call, risk, **kwargs):
        return ApprovalResult(approved=True, auto=True)

    async def no_save(self):
        return None

    monkeypatch.setattr(AgentManager.approval_gate, 'check_approval', always_approve)
    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda n: tool_map.get(n)))
    monkeypatch.setattr(Session, 'save', no_save)
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    async def run_batch(tool_calls, fake_run_tool):
        round_num = [0]

        async def fake_generate(llm, prompt, stream=False, tools=None, **kwargs):
            round_num[0] += 1
            cur = round_num[0]

            async def gen():
                r = LLMResponse()
                if cur == 1:
                    r.tool_calls = tool_calls
                    yield r
                else:
                    r.add_chunk('Done.')
                    yield r

            return gen()

        monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
        monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)

        agent = Agent(
            name='Assistant',
            llm=LLM(provider='openai', api_key='test', model='gpt-5'),
            system_prompt='Test',
            tools=[t_look, t_click, t_check],
        )
        session = Session(agent_id=str(agent.id))
        session.id = 'sess-preview-attr'
        events: list[dict[str, Any]] = []
        run = chat_runs.start_run('u1', str(agent.id), session.id)

        async def sink(ev: Any) -> None:
            if isinstance(ev, dict):
                events.append(ev)
                run.record(ev)

        try:
            await session('Run window batch', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True)
            return events, list(run.events)
        finally:
            chat_runs._RUNS.clear()

    # Case 1: look_at_window(3) queues screenshot, then click_in_window(9, observe=False) succeeds with no screenshot.
    async def run_case1(self, tool, params, **kwargs):
        if tool.name == 'look_at_window':
            tools_misc.queue_image(img_win3)
            return ToolResult(success=True, data="Window 3 'Browser'")
        if tool.name == 'click_in_window':
            return ToolResult(success=True, data="Clicked Window 9 'Editor'")
        return ToolResult(success=True, data='ok')

    events1, run_events1 = await run_batch(
        [
            {'name': 'look_at_window', 'tool_call_id': 'tc_1', 'arguments': {'window_id': 3}},
            {
                'name': 'click_in_window',
                'tool_call_id': 'tc_2',
                'arguments': {'window_id': 9, 'x': 120, 'y': 240, 'observe': False},
            },
        ],
        run_case1,
    )
    previews1 = [e for e in events1 if e.get('type') == 'run_preview']
    with_img1 = [p for p in previews1 if 'image' in p]
    assert len(with_img1) == 1
    assert with_img1[0]['tool_name'] == 'look_at_window'
    assert with_img1[0]['window_id'] == 3
    assert with_img1[0]['window_label'] == 'Browser'
    assert 'point' not in with_img1[0]
    assert with_img1[0]['width'] == 640 and with_img1[0]['height'] == 360

    click_previews1 = [p for p in previews1 if p.get('tool_name') == 'click_in_window']
    assert click_previews1
    assert all('image' not in p for p in click_previews1)
    assert any(p.get('window_id') == 9 and p.get('point') == {'x': 120, 'y': 240, 'normalized': False} for p in click_previews1)

    # Coalesced ChatRun preview for Window 9 must NOT retain Window 3's image
    final_preview1 = next(e for e in run_events1 if e.get('type') == 'run_preview')
    assert final_preview1['window_id'] == 9
    assert 'image' not in final_preview1

    # Case 2: non-preview tool (check_artifact) queues image, then click_in_window(9, observe=False) succeeds.
    async def run_case2(self, tool, params, **kwargs):
        if tool.name == 'check_artifact':
            tools_misc.queue_image(img_artifact)
            return ToolResult(success=True, data='checked')
        if tool.name == 'click_in_window':
            return ToolResult(success=True, data="Clicked Window 9 'Editor'")
        return ToolResult(success=True, data='ok')

    events2, _ = await run_batch(
        [
            {'name': 'check_artifact', 'tool_call_id': 'tc_a', 'arguments': {}},
            {
                'name': 'click_in_window',
                'tool_call_id': 'tc_b',
                'arguments': {'window_id': 9, 'x': 50, 'y': 60, 'observe': False},
            },
        ],
        run_case2,
    )
    previews2 = [e for e in events2 if e.get('type') == 'run_preview']
    assert all('image' not in p for p in previews2)

    # Case 3: both window tools queue their own screenshots -> each preview gets its own image & dimensions.
    async def run_case3(self, tool, params, **kwargs):
        if tool.name == 'look_at_window':
            tools_misc.queue_image(img_win3)
            return ToolResult(success=True, data="Window 3 'Browser'")
        if tool.name == 'click_in_window':
            tools_misc.queue_image(img_win9)
            return ToolResult(success=True, data="Clicked Window 9 'Editor'")
        return ToolResult(success=True, data='ok')

    events3, run_events3 = await run_batch(
        [
            {'name': 'look_at_window', 'tool_call_id': 'tc_3', 'arguments': {'window_id': 3}},
            {
                'name': 'click_in_window',
                'tool_call_id': 'tc_4',
                'arguments': {'window_id': 9, 'x': 200, 'y': 100},
            },
        ],
        run_case3,
    )
    with_img3 = [e for e in events3 if e.get('type') == 'run_preview' and 'image' in e]
    assert len(with_img3) == 2
    assert with_img3[0]['window_id'] == 3 and with_img3[0]['width'] == 640 and with_img3[0]['height'] == 360
    assert 'point' not in with_img3[0]
    assert with_img3[1]['window_id'] == 9 and with_img3[1]['width'] == 800 and with_img3[1]['height'] == 400
    assert with_img3[1]['point'] == {'x': 200, 'y': 100, 'normalized': False}
    final_preview3 = next(e for e in run_events3 if e.get('type') == 'run_preview')
    assert final_preview3['window_id'] == 9 and final_preview3['width'] == 800 and final_preview3['height'] == 400
