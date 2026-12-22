"""Tests for live overlay status events (cognitrix/computer/overlay.py,
cognitrix/computer/vision_loop.py) and Quick Ask telemetry summaries
(scripts/timing_report.py)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from cognitrix.computer import Actor, Driver, current_actor, overlay
from cognitrix.computer.vision_loop import FastHandsRunner
from tests.test_vision_loop import VisionFakeBackend

TIMING_SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'timing_report.py'


@pytest.fixture(scope='module')
def timing_report():
    spec = importlib.util.spec_from_file_location('timing_report_qa_test', TIMING_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _drain_queue(queue: asyncio.Queue) -> list[dict]:
    items: list[dict] = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def _make_driver(*, sandbox: bool = False) -> tuple[Driver, VisionFakeBackend]:
    backend = VisionFakeBackend()
    driver = Driver(backend, sandbox=sandbox)
    driver.settle_s = 0
    return driver, backend


# ── overlay.emit_status / overlay.clear_status ───────────────────────────


async def test_overlay_emit_status_and_clear_status_payloads():
    queue = overlay.hub.subscribe()
    try:
        explicit = overlay.emit_status(
            'Starting · Export CSV',
            step=0,
            max_steps=12,
            window_id=7,
            agent='Assistant',
            agent_id='agent-1',
        )
        ev1 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert explicit == ev1
        assert ev1 == {
            'kind': 'status',
            'action': 'overlay:status',
            'window_id': 7,
            'x': None,
            'y': None,
            'step': 0,
            'max_steps': 12,
            'label': 'Starting · Export CSV',
            'agent': 'Assistant',
            'agent_id': 'agent-1',
        }

        tok = current_actor.set(Actor(agent_id='actor-9', agent='Coder'))
        try:
            overlay.emit_status('Clicking Save', step=2, max_steps=5)
            ev2 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev2 == {
                'kind': 'status',
                'action': 'overlay:status',
                'window_id': 0,
                'x': None,
                'y': None,
                'step': 2,
                'max_steps': 5,
                'label': 'Clicking Save',
                'agent': 'Coder',
                'agent_id': 'actor-9',
            }

            overlay.emit_status('')
            ev3 = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev3['kind'] == 'status'
            assert ev3['step'] is None and ev3['max_steps'] is None
            assert ev3['label'] == ''
        finally:
            current_actor.reset(tok)

        clr1 = overlay.clear_status('agent-1')
        ev4 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert clr1 == ev4
        assert ev4 == {
            'kind': 'status_clear',
            'action': 'overlay:status_clear',
            'window_id': 0,
            'x': None,
            'y': None,
            'label': '',
            'agent': '',
            'agent_id': 'agent-1',
        }

        clr_all = overlay.clear_status()
        ev5 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert clr_all == ev5
        assert ev5['agent_id'] == ''
        assert ev5['kind'] == 'status_clear' and ev5['action'] == 'overlay:status_clear'
    finally:
        overlay.hub.unsubscribe(queue)


# ── FastHandsRunner status emission, secret safety, and cleanup ──────────


async def test_fast_hands_emits_start_step_and_clear_status_on_happy_path():
    driver, backend = _make_driver(sandbox=False)
    backend.effects[(1, 'Go')] = lambda: setattr(backend.trees[1][2], 'name', 'Status: exported')

    decisions = iter([
        {'action': 'set_text', 'element': 0, 'text': 'quarterly', 'label': 'Type search query'},
        {'action': 'click', 'name': 'Go', 'role': 'Button', 'label': 'Run search'},
        {'action': 'done', 'summary': 'Done'},
    ])
    long_goal = 'Search for quarterly tasks and export the matching table rows as a CSV file into Downloads'

    queue = overlay.hub.subscribe()
    tok = current_actor.set(Actor(agent_id='agent-fast', agent='Assistant'))
    try:
        res = await FastHandsRunner().run(
            driver,
            1,
            long_goal,
            max_steps=10,
            vision_caller=lambda obs: next(decisions),
        )
        await asyncio.sleep(0)
        events = _drain_queue(queue)
    finally:
        current_actor.reset(tok)
        overlay.hub.unsubscribe(queue)

    assert res.status == 'done'
    status_events = [e for e in events if e.get('kind') in ('status', 'status_clear')]
    assert len(status_events) == 4

    start_ev, step1_ev, step2_ev, clear_ev = status_events
    assert start_ev['kind'] == 'status' and start_ev['action'] == 'overlay:status'
    assert start_ev['step'] == 0 and start_ev['max_steps'] == 10 and start_ev['window_id'] == 1
    assert start_ev['label'].startswith('Starting · ')
    assert len(start_ev['label']) <= 80
    assert start_ev['agent'] == 'Assistant' and start_ev['agent_id'] == 'agent-fast'

    assert step1_ev['kind'] == 'status' and step1_ev['step'] == 1 and step1_ev['max_steps'] == 10
    assert step1_ev['label'] == 'Type search query'

    assert step2_ev['kind'] == 'status' and step2_ev['step'] == 2 and step2_ev['max_steps'] == 10
    assert step2_ev['label'] == 'Run search'

    assert clear_ev['kind'] == 'status_clear' and clear_ev['action'] == 'overlay:status_clear'
    assert clear_ev['agent_id'] == 'agent-fast'


async def test_fast_hands_emits_escalating_status_before_clear_when_stuck_or_escalated():
    # 1. Stuck after 3 no-op actions -> emits Escalating status right before clear_status.
    driver, _ = _make_driver(sandbox=False)
    queue = overlay.hub.subscribe()
    tok = current_actor.set(Actor(agent_id='agent-stuck', agent='Assistant'))
    try:
        res_stuck = await FastHandsRunner().run(
            driver,
            1,
            'Trigger change',
            max_steps=6,
            vision_caller=lambda obs: {'action': 'click', 'element': 3, 'label': 'Try No-Op'},
        )
        await asyncio.sleep(0)
        events = _drain_queue(queue)
    finally:
        current_actor.reset(tok)
        overlay.hub.unsubscribe(queue)

    assert res_stuck.status == 'escalated'
    status_events = [e for e in events if e.get('kind') in ('status', 'status_clear')]
    assert status_events[0]['label'].startswith('Starting · ')
    assert status_events[-2]['kind'] == 'status'
    assert status_events[-2]['label'] == 'Escalating to full agent…'
    assert status_events[-1]['kind'] == 'status_clear'
    assert status_events[-1]['agent_id'] == 'agent-stuck'

    # 2. Explicit model escalation also emits Escalating status before clear_status.
    driver2, _ = _make_driver(sandbox=False)
    queue2 = overlay.hub.subscribe()
    tok2 = current_actor.set(Actor(agent_id='agent-esc', agent='Assistant'))
    try:
        res_esc = await FastHandsRunner().run(
            driver2,
            1,
            'Handle CAPTCHA',
            max_steps=5,
            vision_caller=lambda obs: {'action': 'escalate', 'reason': 'Needs full model'},
        )
        await asyncio.sleep(0)
        events2 = _drain_queue(queue2)
    finally:
        current_actor.reset(tok2)
        overlay.hub.unsubscribe(queue2)

    assert res_esc.status == 'escalated'
    status_events2 = [e for e in events2 if e.get('kind') in ('status', 'status_clear')]
    assert [e['kind'] for e in status_events2] == ['status', 'status', 'status_clear']
    assert status_events2[1]['label'] == 'Escalating to full agent…'
    assert status_events2[2]['agent_id'] == 'agent-esc'


async def test_fast_hands_status_label_secret_safety_and_length_cap():
    driver, backend = _make_driver(sandbox=False)
    secret_val = 'MyUltraSecretPass99!'
    raw_typed_val = 'PrivateNote-4821-XYZ'
    batch_typed_val = 'BatchSecretPin-9012'
    raw_token = 'ghp_1234567890abcdefghij123456'

    decisions = iter([
        {
            'action': 'set_text',
            'element': 0,
            'text': raw_typed_val,
            'label': f'Typing {raw_typed_val} and {secret_val} into Search',
        },
        {
            'action': 'batch',
            'label': f'Fill {batch_typed_val} with {{{{secret:BANK.pin}}}} and {raw_token}',
            'steps': [
                {'action': 'set_text', 'element': 0, 'text': batch_typed_val},
            ],
        },
        {
            'action': 'type',
            'text': '4821',
            'label': 'Type 4821 now',
        },
        {
            'action': 'click',
            'element': 1,
            'label': 'Click ' + ('very-long-control-description-' * 5),
        },
        {'action': 'done', 'summary': 'Finished'},
    ])

    queue = overlay.hub.subscribe()
    tok = current_actor.set(Actor(agent_id='agent-sec', agent='Assistant'))
    try:
        res = await FastHandsRunner().run(
            driver,
            1,
            f'Update search without revealing {secret_val}',
            secrets=[secret_val],
            vision_caller=lambda obs: next(decisions),
        )
        await asyncio.sleep(0)
        events = _drain_queue(queue)
    finally:
        current_actor.reset(tok)
        overlay.hub.unsubscribe(queue)

    assert res.status == 'done'
    status_events = [e for e in events if e.get('kind') == 'status']
    assert len(status_events) == 5  # start + 4 steps

    for ev in status_events:
        lbl = ev['label']
        assert len(lbl) <= 80, lbl
        assert secret_val not in lbl
        assert raw_typed_val not in lbl
        assert batch_typed_val not in lbl
        assert raw_token not in lbl
        assert '4821' not in lbl
        assert '{{secret:' not in lbl

    # Clear status emitted at end.
    assert any(e.get('kind') == 'status_clear' and e.get('agent_id') == 'agent-sec' for e in events)


async def test_fast_hands_clears_status_on_error_cancel_and_survives_overlay_failures(monkeypatch):
    # 1. CancelledError mid-run still calls clear_status in finally.
    driver, _ = _make_driver(sandbox=False)
    entered = asyncio.Event()

    async def blocking_caller(obs):
        entered.set()
        await asyncio.sleep(10)
        return {'action': 'done'}

    queue = overlay.hub.subscribe()
    tok = current_actor.set(Actor(agent_id='agent-cancel', agent='Assistant'))
    try:
        task = asyncio.create_task(
            FastHandsRunner().run(driver, 1, 'Cancel me', vision_caller=blocking_caller)
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        events = _drain_queue(queue)
    finally:
        current_actor.reset(tok)
        overlay.hub.unsubscribe(queue)

    status_events = [e for e in events if e.get('kind') in ('status', 'status_clear')]
    assert status_events[0]['kind'] == 'status'
    assert status_events[-1]['kind'] == 'status_clear'
    assert status_events[-1]['agent_id'] == 'agent-cancel'

    # 2. Sandbox driver does not emit desktop overlay status by default,
    #    while explicit emit_overlay_status=True opts in cleanly.
    sb_driver, _ = _make_driver(sandbox=True)
    queue_sb = overlay.hub.subscribe()
    tok_sb = current_actor.set(Actor(agent_id='agent-sb', agent='Assistant'))
    try:
        await FastHandsRunner().run(sb_driver, 1, 'Sandbox quiet', vision_caller=lambda obs: {'action': 'done'})
        await asyncio.sleep(0)
        assert [e for e in _drain_queue(queue_sb) if e.get('kind') in ('status', 'status_clear')] == []

        await FastHandsRunner().run(
            sb_driver,
            1,
            'Sandbox opted in',
            emit_overlay_status=True,
            vision_caller=lambda obs: {'action': 'done'},
        )
        await asyncio.sleep(0)
        opted_in = [e for e in _drain_queue(queue_sb) if e.get('kind') in ('status', 'status_clear')]
        assert [e['kind'] for e in opted_in] == ['status', 'status_clear']
    finally:
        current_actor.reset(tok_sb)
        overlay.hub.unsubscribe(queue_sb)

    # 3. Broken overlay.emit_status / clear_status never breaks FastHandsRunner.
    def boom(*_args, **_kwargs):
        raise RuntimeError('overlay broken')

    monkeypatch.setattr(overlay, 'emit_status', boom)
    monkeypatch.setattr(overlay, 'clear_status', boom)
    tok_err = current_actor.set(Actor(agent_id='agent-ok', agent='Assistant'))
    try:
        res = await FastHandsRunner().run(
            driver,
            1,
            'Click Go despite broken overlay',
            vision_caller=lambda obs: {'action': 'done', 'summary': 'Still worked'},
        )
    finally:
        current_actor.reset(tok_err)

    assert res.status == 'done'
    assert res.summary == 'Still worked'


# ── scripts/timing_report.py Quick Ask telemetry ─────────────────────────


def _qa(ts, *, path=None, mode=None, ttft=None, elapsed=None, launch=None, escalated=None, reason=None):
    rec = {'ts': ts, 'kind': 'quick_ask', 'session': 's-qa', 'agent': 'a-qa'}
    if path is not None:
        rec['path'] = path
    if mode is not None:
        rec['mode'] = mode
    if ttft is not None:
        rec['ttft_ms'] = ttft
    if elapsed is not None:
        rec['elapsed_ms'] = elapsed
    if launch is not None:
        rec['launch_ms'] = launch
    if escalated is not None:
        rec['escalated'] = escalated
    if reason is not None:
        rec['escalation_reason'] = reason
    return rec


def test_timing_report_quick_ask_summary_and_render(timing_report, tmp_path, capsys):
    records = [
        _qa('2026-12-22T10:00:00+00:00', path='fast_qa', ttft=200, elapsed=600, escalated=False),
        _qa('2026-12-22T10:00:01+00:00', path='fast_qa', ttft=400, elapsed=1000, escalated=False),
        _qa('2026-12-22T10:00:02+00:00', path='direct_skydive', ttft=300, elapsed=2500, launch=150, escalated=False),
        _qa('2026-12-22T10:00:03+00:00', path='direct_skydive', ttft=500, elapsed=4000, launch=350, escalated=True),
        # Fallback to `mode` when `path` is absent, and escalation detected from `escalation_reason`.
        _qa('2026-12-22T10:00:04+00:00', mode='inline_upgrade', ttft=600, elapsed=3000, reason='hard_thinking'),
    ]

    summary = timing_report.summarise(records)
    assert 'quick_ask' in summary
    qa = summary['quick_ask']
    assert qa['count'] == 5
    assert qa['escalated_count'] == 2
    assert qa['escalation_rate'] == pytest.approx(0.4)

    # ttft values: [200, 300, 400, 500, 600]
    assert qa['ttft_ms'] == {
        'count': 5,
        'p50': pytest.approx(400.0),
        'p90': pytest.approx(560.0),
        'p95': pytest.approx(580.0),
    }
    # elapsed values: [600, 1000, 2500, 3000, 4000]
    assert qa['elapsed_ms']['count'] == 5
    assert qa['elapsed_ms']['p50'] == pytest.approx(2500.0)
    # launch values: [150, 350]
    assert qa['launch_ms'] == {
        'count': 2,
        'p50': pytest.approx(250.0),
        'p90': pytest.approx(330.0),
        'p95': pytest.approx(340.0),
    }

    assert set(qa['by_path']) == {'direct_skydive', 'fast_qa', 'inline_upgrade'}
    assert qa['by_path']['fast_qa']['count'] == 2
    assert qa['by_path']['fast_qa']['ttft_ms']['p50'] == pytest.approx(300.0)
    assert qa['by_path']['fast_qa']['launch_ms'] == {'count': 0, 'p50': None, 'p90': None, 'p95': None}
    assert qa['by_path']['direct_skydive']['count'] == 2
    assert qa['by_path']['direct_skydive']['launch_ms']['p50'] == pytest.approx(250.0)
    assert qa['by_path']['inline_upgrade']['count'] == 1
    assert qa['by_path']['inline_upgrade']['elapsed_ms']['p50'] == pytest.approx(3000.0)

    rendered = timing_report.render(summary)
    assert 'Quick Ask' in rendered
    assert 'requests: 5  escalated: 2 (40.0%)' in rendered
    assert 'ttft_ms: p50 400  p90 560  p95 580  n 5' in rendered
    assert 'launch_ms: p50 250  p90 330  p95 340  n 2' in rendered
    assert 'fast_qa' in rendered
    assert 'direct_skydive' in rendered
    assert 'inline_upgrade' in rendered

    # CLI JSON & text modes round-trip via file.
    log_path = tmp_path / 'timing.jsonl'
    log_path.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')
    assert timing_report.main(['--file', str(log_path), '--json']) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed['quick_ask']['count'] == 5
    assert parsed['quick_ask']['escalation_rate'] == pytest.approx(0.4)


def test_timing_report_quick_ask_empty_backwards_compatible(timing_report):
    non_qa_records = [
        {
            'ts': '2026-12-22T10:00:00+00:00',
            'kind': 'model_call',
            'session': 's',
            'agent': 'a',
            'provider': 'openai',
            'model': 'gpt-5.4-mini',
            'ttft_ms': 180,
            'stream_ms': 900,
            'error': False,
        },
        {
            'ts': '2026-12-22T10:00:01+00:00',
            'kind': 'turn',
            'session': 's',
            'agent': 'a',
            'turn_s': 1.2,
            'computer': None,
        },
    ]

    summary = timing_report.summarise(non_qa_records)
    assert 'quick_ask' not in summary
    rendered = timing_report.render(summary)
    assert 'Quick Ask' not in rendered

    empty_summary = timing_report.summarise([])
    assert 'quick_ask' not in empty_summary
    assert 'Quick Ask' not in timing_report.render(empty_summary)
