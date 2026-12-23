"""Tests for live overlay status events (cognitrix/computer/overlay.py,
cognitrix/computer/vision_loop.py) and Quick Ask telemetry summaries
(scripts/timing_report.py)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import cognitrix.computer as computer
from cognitrix import app_settings
from cognitrix.computer import Actor, Driver, Element, current_actor, overlay
from cognitrix.computer.vision_loop import (
    FastHandsConfig,
    FastHandsRunner,
    VisionAction,
    _safe_overlay_step_label,
)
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


async def test_overlay_emit_status_last_seen_clamping_scrubbing_and_stop_clears_status(monkeypatch):
    queue = overlay.hub.subscribe()
    raw_token = 'ghp_1234567890abcdefghij123456'
    sk_token = 'sk-live-1234567890abcdefghij'
    prev_last_seen = dict(overlay.hub.last_seen)
    try:
        # 1. Populates hub.last_seen when current_actor has agent_id and session_id,
        #    and clamps negative step / max_steps to 0.
        tok = current_actor.set(
            Actor(agent_id='agent-m8', agent='Assistant', session_id='sess-m8', user_id='user-m8')
        )
        try:
            ev = overlay.emit_status(
                f'Check {{{{ secret:BANK.password }}}} and {raw_token}',
                step=-4,
                max_steps=-2,
            )
            queued = await asyncio.wait_for(queue.get(), timeout=1.0)
            assert ev == queued
            assert ev['step'] == 0
            assert ev['max_steps'] == 0
            assert '{{ secret:BANK.password }}' not in ev['label']
            assert 'BANK.password' not in ev['label']
            assert raw_token not in ev['label']
            assert overlay.hub.last_seen['agent-m8'] == ('user-m8', 'sess-m8')
        finally:
            current_actor.reset(tok)

        # Does not overwrite last_seen when session_id is missing.
        tok_no_sess = current_actor.set(Actor(agent_id='agent-m8', agent='Assistant'))
        try:
            overlay.emit_status('Still running', step=1, max_steps=5)
            await asyncio.wait_for(queue.get(), timeout=1.0)
            assert overlay.hub.last_seen['agent-m8'] == ('user-m8', 'sess-m8')
        finally:
            current_actor.reset(tok_no_sess)

        # 2. Defensive scrubbing in wait_countdown for placeholder variants and raw tokens.
        res = await overlay.wait_countdown(
            0.02,
            f'Send {{{{ SECRET:MAIL.token }}}} with {sk_token}',
            countdown_id='cd-scrub-direct',
            agent_id='agent-m8',
        )
        assert res.completed is True
        cd_start = await asyncio.wait_for(queue.get(), timeout=1.0)
        cd_end = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert cd_start['kind'] == 'countdown'
        assert 'MAIL.token' not in cd_start['label']
        assert sk_token not in cd_start['label']
        assert '[hidden]' in cd_start['label']
        assert cd_end['kind'] == 'countdown_end'

        # 3. overlay.stop emits status_clear for matching agent (and all when None).
        monkeypatch.setattr(computer, 'get_driver', lambda: SimpleNamespace(stop_agent=lambda aid: None))
        overlay.stop('agent-m8')
        clr_one = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert clr_one['kind'] == 'status_clear'
        assert clr_one['action'] == 'overlay:status_clear'
        assert clr_one['agent_id'] == 'agent-m8'

        overlay.stop()
        clr_all = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert clr_all['kind'] == 'status_clear'
        assert clr_all['agent_id'] == ''
    finally:
        overlay.hub.last_seen.clear()
        overlay.hub.last_seen.update(prev_last_seen)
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


async def test_fast_hands_does_not_emit_futile_escalating_status_before_clear():
    # 1. Stuck after 3 no-op actions -> emits start + step labels + clear_status (no futile Escalating emit).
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
    assert all('Escalating to full agent' not in e.get('label', '') for e in status_events)
    assert [e['kind'] for e in status_events] == ['status', 'status', 'status', 'status', 'status_clear']
    assert status_events[-1]['agent_id'] == 'agent-stuck'

    # 2. Explicit model escalation emits only start + clear_status (callers that take over emit their own badge).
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
    assert [e['kind'] for e in status_events2] == ['status', 'status_clear']
    assert all('Escalating to full agent' not in e.get('label', '') for e in status_events2)
    assert status_events2[1]['agent_id'] == 'agent-esc'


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
            'label': f'Fill {batch_typed_val} with {{{{ secret:BANK.password }}}} and {raw_token}',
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
        {'action': 'done', 'summary': f'Finished with {secret_val} and {raw_token}'},
    ])

    queue = overlay.hub.subscribe()
    progress: list[str] = []
    tok = current_actor.set(Actor(agent_id='agent-sec', agent='Assistant'))
    try:
        res = await FastHandsRunner().run(
            driver,
            1,
            f'Update search without revealing {secret_val}',
            secrets=[secret_val],
            on_progress=progress.append,
            vision_caller=lambda obs: next(decisions),
        )
        await asyncio.sleep(0)
        events = _drain_queue(queue)
    finally:
        current_actor.reset(tok)
        overlay.hub.unsubscribe(queue)

    assert res.status == 'done'
    assert secret_val not in res.summary
    assert raw_token not in res.summary
    assert secret_val not in res.trace_text()
    assert raw_token not in res.trace_text()
    assert all(secret_val not in p and raw_token not in p for p in progress)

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
        assert 'secret:' not in lbl.lower()

    # Clear status emitted at end.
    assert any(e.get('kind') == 'status_clear' and e.get('agent_id') == 'agent-sec' for e in events)


async def test_secret_placeholder_whitespace_case_variants_and_safe_step_label_static_fallback():
    driver, backend = _make_driver(sandbox=False)

    # 1. Whitespace/case placeholder variants in goal are rejected immediately.
    for variant in (
        'Sign in with {{ secret:BANK.password }}',
        'Use {{   SECRET:BANK.password  }}',
        'Fill {{Secret:api_key}} now',
    ):
        res_goal = await FastHandsRunner().run(
            driver,
            1,
            variant,
            vision_caller=lambda obs: {'action': 'done'},
        )
        assert res_goal.status == 'escalated'
        assert 'placeholder' in (res_goal.escalation_reason or '').lower()

    # 2. Whitespace/case placeholder variants emitted by the vision model in single or batch steps are rejected.
    res_action = await FastHandsRunner().run(
        driver,
        1,
        'Fill field',
        vision_caller=lambda obs: {'action': 'set_text', 'element': 0, 'text': '{{ secret:BANK.password }}'},
    )
    assert res_action.status == 'escalated'
    assert backend.actions_executed == []

    res_batch = await FastHandsRunner().run(
        driver,
        1,
        'Fill batch field',
        vision_caller=lambda obs: {
            'action': 'batch',
            'steps': [{'action': 'type', 'text': '{{ SECRET:BANK.pin }}'}],
        },
    )
    assert res_batch.status == 'escalated'
    assert backend.actions_executed == []

    # 3. _safe_overlay_step_label falls back to strictly static string when target_name echoes typed text,
    #    and guards partial/token overlap from typed text.
    leaky_el = Element('entry', 'PrivateToken99', value='', rect=(0, 0, 100, 30))
    lbl_target_echo = _safe_overlay_step_label(
        VisionAction(action='set_text', element=0, text='PrivateToken99', label='Set PrivateToken99'),
        leaky_el,
    )
    assert lbl_target_echo == 'Setting text'

    lbl_partial_token = _safe_overlay_step_label(
        VisionAction(action='set_text', element=0, text='PrivateNote-4821-XYZ', label='Entering PrivateNote'),
        Element('entry', 'Notes', value='', rect=(0, 0, 100, 30)),
    )
    assert 'PrivateNote' not in lbl_partial_token
    assert lbl_partial_token == "Setting text in 'Notes'"

    lbl_prefix_overlap = _safe_overlay_step_label(
        VisionAction(action='type', text='SuperSecretPassphrase99', label='Typing SuperSecret...'),
        None,
    )
    assert 'SuperSecret' not in lbl_prefix_overlap
    assert lbl_prefix_overlap == 'Typing text'

    # Escalate reason scrubbing.
    secret_val = 'MyUltraSecretPass99!'
    esc_progress: list[str] = []
    res_esc_scrub = await FastHandsRunner().run(
        driver,
        1,
        'Check screen',
        secrets=[secret_val],
        on_progress=esc_progress.append,
        vision_caller=lambda obs: {'action': 'escalate', 'reason': f'Saw {secret_val} on screen'},
    )
    assert res_esc_scrub.status == 'escalated'
    assert secret_val not in (res_esc_scrub.escalation_reason or '')
    assert all(secret_val not in msg for msg in esc_progress)


async def test_fast_hands_scrubs_countdown_labels_single_step_and_batch():
    secret_val = 'MyUltraSecretPass99!'
    raw_token = 'ghp_1234567890abcdefghij123456'

    # 1. Single-step safety countdown scrubs known secrets, placeholder variants, and raw tokens.
    driver, _ = _make_driver(sandbox=False)
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue = overlay.hub.subscribe()
    try:
        runner = FastHandsRunner(config=FastHandsConfig(countdown_poll_s=0.02))
        task = asyncio.create_task(
            runner.run(
                driver,
                2,
                'Send the drafted email',
                secrets=[secret_val],
                vision_caller=lambda obs: {
                    'action': 'click',
                    'element': 2,
                    'label': f'Send {secret_val} with {{{{ secret:BANK.acct }}}} and {raw_token}',
                },
            )
        )
        cd_ev = None
        for _ in range(10):
            cand = await asyncio.wait_for(queue.get(), timeout=2.0)
            if cand.get('kind') == 'countdown':
                cd_ev = cand
                break
        assert cd_ev is not None
        assert secret_val not in cd_ev['label']
        assert raw_token not in cd_ev['label']
        assert 'BANK.acct' not in cd_ev['label']
        overlay.cancel_countdown(cd_ev['countdown_id'])
        res_single = await asyncio.wait_for(task, timeout=2.0)
    finally:
        overlay.hub.unsubscribe(queue)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert res_single.status == 'stopped'
    assert secret_val not in (res_single.stopped_reason or '')

    # 2. Mid-batch countdown revealed after step 0 also scrubs countdown label.
    driver2, backend2 = _make_driver(sandbox=False)
    backend2.effects[(1, 'Go')] = lambda: backend2.trees[1].__setitem__(
        2, Element('Button', 'Send Email', actions=['invoke'], rect=(20, 80, 160, 120))
    )
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue2 = overlay.hub.subscribe()
    try:
        runner2 = FastHandsRunner(config=FastHandsConfig(countdown_poll_s=0.02))
        task2 = asyncio.create_task(
            runner2.run(
                driver2,
                1,
                'Open compose and send',
                secrets=[secret_val],
                vision_caller=lambda obs: {
                    'action': 'batch',
                    'steps': [
                        {'action': 'click', 'element': 1},
                        {
                            'action': 'click',
                            'element': 2,
                            'label': f'Send {secret_val} {{{{ SECRET:MAIL.acct }}}} {raw_token}',
                        },
                    ],
                },
            )
        )
        cd_ev2 = None
        for _ in range(15):
            cand = await asyncio.wait_for(queue2.get(), timeout=2.0)
            if cand.get('kind') == 'countdown':
                cd_ev2 = cand
                break
        assert cd_ev2 is not None
        assert secret_val not in cd_ev2['label']
        assert raw_token not in cd_ev2['label']
        assert 'MAIL.acct' not in cd_ev2['label']
        overlay.cancel_countdown(cd_ev2['countdown_id'])
        res_batch = await asyncio.wait_for(task2, timeout=2.0)
    finally:
        overlay.hub.unsubscribe(queue2)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert res_batch.status == 'stopped'
    assert secret_val not in (res_batch.stopped_reason or '')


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


async def test_fast_hands_mid_run_exception_clears_status_and_scrubs_secrets():
    driver, _ = _make_driver(sandbox=False)
    secret_val = 'MyUltraSecretPass99!'
    raw_token = 'ghp_1234567890abcdefghij123456'

    def exploding_look(*_args, **_kwargs):
        raise RuntimeError(f'Capture failed with {secret_val} and {raw_token}')

    driver.look = exploding_look

    queue = overlay.hub.subscribe()
    tok = current_actor.set(Actor(agent_id='agent-boom', agent='Assistant'))
    try:
        res = await FastHandsRunner().run(
            driver,
            1,
            'Inspect window',
            secrets=[secret_val],
            vision_caller=lambda obs: {'action': 'done'},
        )
        await asyncio.sleep(0)
        events = _drain_queue(queue)
    finally:
        current_actor.reset(tok)
        overlay.hub.unsubscribe(queue)

    assert res.status == 'escalated'
    assert 'RuntimeError' in (res.escalation_reason or '')
    assert secret_val not in (res.escalation_reason or '')
    assert raw_token not in (res.escalation_reason or '')
    assert secret_val not in res.trace_text()
    assert raw_token not in res.trace_text()

    status_events = [e for e in events if e.get('kind') in ('status', 'status_clear')]
    assert [e['kind'] for e in status_events] == ['status', 'status_clear']
    assert status_events[-1]['agent_id'] == 'agent-boom'


# ── scripts/timing_report.py Quick Ask telemetry ─────────────────────────


def _qa(
    ts,
    *,
    path=None,
    mode=None,
    ttft=None,
    elapsed=None,
    launch=None,
    escalated=None,
    escalation_mode=None,
    reason=None,
):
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
    if escalation_mode is not None:
        rec['escalation_mode'] = escalation_mode
    if reason is not None:
        rec['escalation_reason'] = reason
    return rec


def test_timing_report_quick_ask_summary_and_render(timing_report, tmp_path, capsys):
    records = [
        _qa('2026-12-22T10:00:00+00:00', path='fast_triage', ttft=200, elapsed=600, escalated=False),
        _qa('2026-12-22T10:00:01+00:00', path='direct_computer', ttft=300, elapsed=2500, launch=150, escalated=False),
        _qa('2026-12-22T10:00:02+00:00', path='direct_show', ttft=400, elapsed=1000, launch=250, escalated=False),
        _qa('2026-12-22T10:00:03+00:00', path='escalated_inline', ttft=500, elapsed=3000, escalated=True, escalation_mode='inline'),
        # Fallback: missing `escalated` detected from `escalation_mode='background'`.
        _qa('2026-12-22T10:00:04+00:00', path='escalated_background', ttft=600, elapsed=4000, launch=350, escalation_mode='background'),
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
    # launch values: [150, 250, 350]
    assert qa['launch_ms'] == {
        'count': 3,
        'p50': pytest.approx(250.0),
        'p90': pytest.approx(330.0),
        'p95': pytest.approx(340.0),
    }

    assert set(qa['by_path']) == {
        'fast_triage',
        'direct_computer',
        'direct_show',
        'escalated_inline',
        'escalated_background',
    }
    assert qa['by_path']['fast_triage']['count'] == 1
    assert qa['by_path']['fast_triage']['launch_ms'] == {'count': 0, 'p50': None, 'p90': None, 'p95': None}
    assert qa['by_path']['direct_computer']['launch_ms']['p50'] == pytest.approx(150.0)
    assert qa['by_path']['escalated_background']['elapsed_ms']['p50'] == pytest.approx(4000.0)

    rendered = timing_report.render(summary)
    assert 'Quick Ask' in rendered
    assert 'requests: 5  escalated: 2 (40.0%)' in rendered
    assert 'ttft_ms: p50 400  p90 560  p95 580  n 5' in rendered
    assert 'launch_ms: p50 250  p90 330  p95 340  n 3' in rendered
    # Width 22 aligns 'escalated_background' (20 chars) with two trailing spaces before ' n '.
    assert '    escalated_background   n 1' in rendered
    for path_name in ('fast_triage', 'direct_computer', 'direct_show', 'escalated_inline', 'escalated_background'):
        assert path_name in rendered

    # CLI JSON & text modes round-trip via rotated + live files.
    (tmp_path / 'timing.jsonl.1').write_text(json.dumps(records[0]) + '\n', encoding='utf-8')
    log_path = tmp_path / 'timing.jsonl'
    log_path.write_text(''.join(json.dumps(r) + '\n' for r in records[1:]), encoding='utf-8')
    assert timing_report.main(['--file', str(log_path), '--json']) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed['quick_ask']['count'] == 5
    assert parsed['quick_ask']['escalation_rate'] == pytest.approx(0.4)


def test_timing_report_handles_nan_naive_timestamps_and_string_booleans(timing_report, tmp_path):
    records = [
        # NaN / Inf / negative latencies must be ignored cleanly by _nums.
        _qa('2026-12-22T09:00:00', path='fast_triage', ttft=float('nan'), elapsed=500, escalated='false'),
        _qa('2026-12-22T10:00:00', path='fast_triage', ttft=float('inf'), elapsed=-10, escalated='0'),
        _qa('2026-12-22T10:00:01', path='direct_computer', ttft=200, elapsed=1000, launch=float('-inf'), escalated='no'),
        _qa('2026-12-22T10:00:02', path='direct_show', ttft=400, elapsed=2000, launch=100, escalated=''),
        _qa('2026-12-22T10:00:03', path='escalated_inline', ttft=600, elapsed=3000, escalated='true'),
        _qa('2026-12-22T10:00:04', path='escalated_background', ttft=800, elapsed=4000, escalation_mode='background'),
        _qa('not-a-timestamp', path='fast_triage', ttft=100, elapsed=200, escalated=False),
    ]

    log_path = tmp_path / 'timing.jsonl'
    log_path.write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')

    # --since with naive ISO timestamps in log attaches UTC and does not raise TypeError.
    since = timing_report.parse_since('2026-12-22T09:30:00Z')
    loaded = timing_report.load(timing_report.log_files(log_path), since=since)
    # Excludes 09:00:00 (too old) and 'not-a-timestamp' (invalid), keeps the 5 records >= 09:30:00.
    assert len(loaded) == 5

    summary = timing_report.summarise(loaded)
    qa = summary['quick_ask']
    assert qa['count'] == 5
    # String '0', 'no', '' -> False; 'true' and escalation_mode='background' -> True.
    assert qa['escalated_count'] == 2
    assert qa['escalation_rate'] == pytest.approx(0.4)
    # Only finite, non-negative values remain: ttft [200, 400, 600, 800], elapsed [1000, 2000, 3000, 4000], launch [100].
    assert qa['ttft_ms']['count'] == 4
    assert qa['ttft_ms']['p50'] == pytest.approx(500.0)
    assert qa['elapsed_ms']['count'] == 4
    assert qa['elapsed_ms']['p50'] == pytest.approx(2500.0)
    assert qa['launch_ms']['count'] == 1
    assert qa['launch_ms']['p50'] == pytest.approx(100.0)

    # Also verify 'false' string directly (excluded by --since above, check over all records).
    all_summary = timing_report.summarise(records[:6])
    assert all_summary['quick_ask']['escalated_count'] == 2
    assert all_summary['quick_ask']['ttft_ms']['count'] == 4
    assert all_summary['quick_ask']['elapsed_ms']['count'] == 5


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
