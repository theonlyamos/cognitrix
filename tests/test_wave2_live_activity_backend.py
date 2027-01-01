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
    assert previews[1]['width'] == 480
    assert previews[1]['height'] == 270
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

    await session('Click Chrome and verify', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True)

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
    assert with_img[0]['width'] == 480
    assert with_img[0]['height'] == 240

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
    events: list[dict[str, Any]] = []

    async def sink(ev: Any) -> None:
        if isinstance(ev, dict):
            events.append(ev)

    ctx = ToolExecutionContext(
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        folders=(Folder(str(tmp_path), WRITE, 'work', True),),
    )
    await session('Check repo', agent, 'web', True, sink, {'type': 'generate', 'action': 'chat'}, True, tool_context=ctx)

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
