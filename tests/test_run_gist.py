"""Tests for rolling background live gist tracker (no DB/network)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from cognitrix.sessions import run_gist


def test_clean_gist_strips_noise_and_enforces_length():
    assert run_gist.clean_gist('<think>internal thoughts</think>Status: "**Checking tests**."') == 'Checking tests'
    assert run_gist.clean_gist('Gist: "Reading auth module"\nExtra explanation line') == 'Reading auth module'
    assert run_gist.clean_gist('  - `Running pytest`.  ') == 'Running pytest'
    assert run_gist.clean_gist('<reasoning>hmm</reasoning>\n   ') == ''
    assert run_gist.clean_gist('') == ''

    long_raw = 'Analyzing ' + ' ".join(["very_long_module_name"] * 12)'
    cleaned = run_gist.clean_gist('Checking ' + 'word ' * 30)
    assert cleaned.endswith('…')
    assert len(cleaned) <= 96
    assert len(run_gist.clean_gist(long_raw)) <= 96


async def test_tracker_timing_early_trigger_interval_and_dedup():
    now = 100.0
    emitted: list[str] = []
    prompts_seen: list[list[dict[str, str]]] = []
    replies = iter([
        SimpleNamespace(llm_response='Checking failing tests', error=None),
        SimpleNamespace(llm_response='Checking failing tests', error=None),  # duplicate -> suppressed
        SimpleNamespace(llm_response='Editing auth module', error=None),
    ])

    async def fake_llm(prompt, stream=False):
        prompts_seen.append(prompt)
        return next(replies)

    async def emit(text: str) -> None:
        emitted.append(text)

    tracker = run_gist.RunGistTracker(
        'Fix failing auth tests',
        SimpleNamespace(llm=None),
        emit,
        min_elapsed_s=15.0,
        min_interval_s=15.0,
        early_tool_threshold=4,
        early_elapsed_s=10.0,
        llm_factory=lambda: fake_llm,
        clock=lambda: now,
    )

    # Not dirty yet -> does not schedule
    now = 120.0
    assert not tracker.maybe_schedule()

    # Reset clock scenario: test early threshold (< 10s with 4 tools -> False; >= 10s -> True)
    now = 100.0
    tracker2 = run_gist.RunGistTracker(
        'Fix failing auth tests',
        SimpleNamespace(llm=None),
        emit,
        min_elapsed_s=15.0,
        min_interval_s=15.0,
        early_tool_threshold=4,
        early_elapsed_s=10.0,
        llm_factory=lambda: fake_llm,
        clock=lambda: now,
    )
    for i in range(4):
        tracker2.record_tool('read_file', {'path': f'file_{i}.py'})
    now = 109.0
    assert not tracker2.maybe_schedule()

    now = 110.0
    assert tracker2.maybe_schedule()
    assert tracker2._task is not None
    await tracker2._task
    assert emitted == ['Checking failing tests']

    # Within min_interval_s -> blocked even when dirty
    tracker2.record_reasoning('Thinking about next edit')
    now = 120.0
    assert not tracker2.maybe_schedule()

    # Past min_interval_s, duplicate gist is not emitted
    now = 125.0
    assert tracker2.maybe_schedule()
    await tracker2._task
    assert emitted == ['Checking failing tests']

    # New dirty update after min_interval_s emits changed gist
    tracker2.record_tool('edit_file', {'path': 'auth.py'}, status='done')
    now = 140.0
    assert tracker2.maybe_schedule()
    await tracker2._task
    assert emitted == ['Checking failing tests', 'Editing auth module']
    assert len(prompts_seen) == 3


async def test_tracker_buffers_bounded_and_usage_sink_cleared(monkeypatch):
    now = 0.0
    sink_calls: list[object] = []
    prompts_seen: list[str] = []

    from cognitrix import usage

    monkeypatch.setattr(usage, 'set_sink', lambda val: sink_calls.append(val))

    async def fake_llm(prompt, stream=False):
        prompts_seen.append(prompt[1]['content'])
        return SimpleNamespace(llm_response='Running final checks', error=None)

    emitted: list[str] = []

    async def emit(text: str) -> None:
        emitted.append(text)

    tracker = run_gist.RunGistTracker(
        'Check buffers',
        SimpleNamespace(llm=None),
        emit,
        llm_factory=lambda: fake_llm,
        clock=lambda: now,
    )
    for i in range(15):
        tracker.record_tool('read_file', {'path': f'f{i}.py'})
    tracker.record_reasoning('A' * 300 + 'B' * 250)

    now = 20.0
    assert tracker.maybe_schedule()
    await tracker._task

    assert sink_calls == [None]
    assert emitted == ['Running final checks']
    user_msg = prompts_seen[0]
    assert 'f4.py' not in user_msg
    assert 'f5.py' in user_msg
    assert 'f14.py' in user_msg
    assert len(tracker._reasoning) == 400


async def test_tracker_close_cancels_inflight_and_handles_timeout():
    now = 0.0
    emitted: list[str] = []
    started = asyncio.Event()

    async def slow_llm(prompt, stream=False):
        started.set()
        await asyncio.sleep(5.0)
        return SimpleNamespace(llm_response='Should not emit', error=None)

    async def emit(text: str) -> None:
        emitted.append(text)

    tracker = run_gist.RunGistTracker(
        'Slow job',
        SimpleNamespace(llm=None),
        emit,
        timeout_s=0.05,
        llm_factory=lambda: slow_llm,
        clock=lambda: now,
    )
    tracker.record_tool('bash', {'command': 'sleep 5'})
    now = 20.0
    assert tracker.maybe_schedule()
    await started.wait()
    tracker.close()
    assert tracker.closed
    assert not tracker.maybe_schedule()
    await asyncio.gather(tracker._task, return_exceptions=True)
    assert emitted == []

    # Timeout path also does not raise or emit
    tracker_timeout = run_gist.RunGistTracker(
        'Timeout job',
        SimpleNamespace(llm=None),
        emit,
        timeout_s=0.02,
        llm_factory=lambda: slow_llm,
        clock=lambda: now,
    )
    tracker_timeout.record_tool('bash', {'command': 'pytest'})
    now = 40.0
    assert tracker_timeout.maybe_schedule()
    await tracker_timeout._task
    assert emitted == []


async def test_tracker_default_llm_resolution_uses_background_and_side_llm(monkeypatch):
    now = 0.0
    calls: list[tuple[str, object]] = []

    fake_bg = SimpleNamespace(provider='openai', model='gpt-5.4-mini', is_headless_harness=False)

    async def side_callable(prompt, stream=False):
        return SimpleNamespace(llm_response='Inspecting config files', error=None)

    monkeypatch.setattr('cognitrix.sessions.side_questions._load_llm', lambda agent: None)
    monkeypatch.setattr(
        'cognitrix.providers.side.background_llm',
        lambda llm, tier='fast': (calls.append(('bg', tier)) or fake_bg, ''),
    )
    monkeypatch.setattr(
        'cognitrix.providers.side.side_llm',
        lambda llm: calls.append(('side', llm)) or side_callable,
    )

    emitted: list[str] = []

    async def emit(text: str) -> None:
        emitted.append(text)

    tracker = run_gist.RunGistTracker(
        'Inspect config',
        SimpleNamespace(llm=SimpleNamespace(provider='claude-code', model='sonnet')),
        emit,
        clock=lambda: now,
    )
    tracker.record_tool('read_file', {'path': 'pyproject.toml'})
    now = 20.0
    assert tracker.maybe_schedule()
    await tracker._task

    assert calls[0] == ('bg', 'fast')
    assert calls[1] == ('side', fake_bg)
    assert emitted == ['Inspecting config files']
