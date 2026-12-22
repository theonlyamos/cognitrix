"""Tests for fast tiered local safety gate, overlay countdown/cancel, and mouse
takeover (cognitrix/computer/safety.py)."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from cognitrix import app_settings
from cognitrix.computer import Element, overlay
from cognitrix.computer.safety import (
    GateResult,
    MouseTakeoverDetector,
    SafetyDecision,
    evaluate_action,
    gate_action,
)


def test_evaluate_action_benign_and_read_only_allowed():
    assert evaluate_action('click', label='Settings').verdict == 'allow'
    assert evaluate_action('type', label='Search', text='quarterly report').verdict == 'allow'
    assert evaluate_action('look_at_window', window_title='1Password Vault').verdict == 'allow'
    assert evaluate_action('scroll_window', window_title='Checkout - Stripe').verdict == 'allow'
    # Clicking Cancel on a destructive or checkout dialog is safe.
    assert evaluate_action('click', label='Cancel', window_title='Delete your account').verdict == 'allow'
    assert evaluate_action('click', label='Cancel', window_title='Checkout - Stripe').verdict == 'allow'


def test_evaluate_action_credentials_and_password_fields():
    # Password manager window -> block.
    pm = evaluate_action('click', label='Unlock', window_title='Bitwarden - Vault')
    assert pm.verdict == 'block' and pm.category == 'credentials'

    # Typing raw password into password role -> block.
    raw_pw = evaluate_action(
        'type_in_window',
        element=Element('password text', 'Password'),
        text='hunter2-secret',
    )
    assert raw_pw.verdict == 'block' and raw_pw.category == 'credentials'

    # Clicking/focusing a password field or typing a saved placeholder -> escalate.
    click_pw = evaluate_action('click_element', element=Element('password text', 'Password'))
    assert click_pw.verdict == 'escalate' and click_pw.category == 'credentials'

    placeholder_pw = evaluate_action(
        'set_text',
        element=Element('password text', 'Password'),
        text='{{secret:GITHUB.password}}',
    )
    assert placeholder_pw.verdict == 'escalate' and placeholder_pw.category == 'credentials'

    # Credential / API key field label -> escalate (or block raw text).
    api_field = evaluate_action('click', label='API key')
    assert api_field.verdict == 'escalate' and api_field.category == 'credentials'

    reveal = evaluate_action('click', label='Reveal password')
    assert reveal.verdict == 'escalate' and reveal.category == 'credentials'

    # Raw private key typed anywhere -> block.
    key_blob = evaluate_action('type', label='Notes', text='-----BEGIN RSA PRIVATE KEY-----\nabc')
    assert key_blob.verdict == 'block' and key_blob.category == 'credentials'


@pytest.mark.parametrize(
    'kwargs',
    [
        {'label': 'Pay $49.00'},
        {'label': 'Purchase now'},
        {'label': 'Proceed to Checkout'},
        {'label': 'Transfer $500'},
        {'label': 'Wire transfer'},
        {'label': 'Confirm', 'window_title': 'Stripe Checkout', 'url': 'https://checkout.stripe.com/c/pay'},
    ],
)
def test_evaluate_action_payment_escalates(kwargs):
    decision = evaluate_action('click_element', **kwargs)
    assert decision.verdict == 'escalate'
    assert decision.category == 'payment'
    assert decision.matched_rule != ''


@pytest.mark.parametrize('label', ['Send', 'Send Email', 'Submit', 'Post Comment', 'Publish', 'Reply', 'Reply All'])
def test_evaluate_action_send_and_submit_triggers_countdown(label):
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '4.5')
    try:
        decision = evaluate_action('click_element', label=label)
    finally:
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)
    assert decision.verdict == 'countdown'
    assert decision.category == 'send'
    assert decision.countdown_s == pytest.approx(4.5)


def test_evaluate_action_send_shortcut_triggers_countdown():
    decision = evaluate_action('press_key', text='ctrl+enter', window_title='Compose - Gmail')
    assert decision.verdict == 'countdown'
    assert decision.category == 'send'
    assert decision.countdown_s == pytest.approx(3.0)


def test_evaluate_action_soft_delete_vs_permanent_delete():
    for soft in ('Delete', 'Remove item', 'Move to Trash', 'Trash'):
        d = evaluate_action('click_element', label=soft)
        assert d.verdict == 'countdown' and d.category == 'delete' and d.countdown_s == pytest.approx(3.0)

    for perm in (
        {'label': 'Permanently delete'},
        {'label': 'Delete permanently'},
        {'label': 'Delete account'},
        {'label': 'Empty Trash'},
        {'label': 'Delete', 'window_title': 'Confirm permanently delete repository'},
        {'label': 'Confirm', 'window_title': 'Delete your account'},
    ):
        d = evaluate_action('click_element', **perm)
        assert d.verdict == 'escalate' and d.category == 'permanent_delete', perm

    shift_del = evaluate_action('press_key', text='shift+delete')
    assert shift_del.verdict == 'escalate' and shift_del.category == 'permanent_delete'


def test_evaluate_action_is_microsecond_fast_and_no_raw_getenv():
    src = Path('cognitrix/computer/safety.py').read_text(encoding='utf-8')
    assert 'os.getenv' not in src and 'os.environ' not in src

    # Warm-up then time 500 evaluations across all tiers.
    evaluate_action('click', label='Next')
    t0 = time.perf_counter()
    for _ in range(500):
        evaluate_action('click', label='Open file')
        evaluate_action('click', label='Send Email')
        evaluate_action('click', label='Pay $10')
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    per_call_us = (elapsed_ms * 1000.0) / 1500.0
    # Generous threshold for loaded CI machines; typically ~5-30 us.
    assert per_call_us < 500.0


async def test_gate_action_allow_and_block():
    allow_dec = SafetyDecision('allow', 'benign', 'ok')
    res_allow = await gate_action(allow_dec)
    assert isinstance(res_allow, GateResult) and res_allow.allowed is True and bool(res_allow) is True

    block_dec = SafetyDecision('block', 'credentials', 'blocked')
    res_block = await gate_action(block_dec, escalate_check=lambda d: True)
    assert res_block.allowed is False and res_block.verdict == 'block'


async def test_gate_action_escalate_is_fail_closed():
    esc = SafetyDecision('escalate', 'payment', 'Pay $99')

    # Missing escalate_check -> fail closed.
    r_none = await gate_action(esc)
    assert r_none.allowed is False and r_none.escalated is True and r_none.approved is False

    # Denied -> fail closed.
    r_false = await gate_action(esc, escalate_check=lambda d: False)
    assert r_false.allowed is False and r_false.approved is False

    # Truthy non-bool (e.g. accidental dict/string) or None -> fail closed (must return True).
    r_none_ret = await gate_action(esc, escalate_check=lambda d: None)
    assert r_none_ret.allowed is False

    # Exception in approver -> fail closed.
    async def boom(d):
        raise RuntimeError('approval service down')

    r_err = await gate_action(esc, escalate_check=boom)
    assert r_err.allowed is False and 'fail-closed' in r_err.reason

    # Explicit async True -> allowed.
    seen = []

    async def approve(d):
        seen.append(d)
        return True

    r_ok = await gate_action(esc, escalate_check=approve)
    assert r_ok.allowed is True and r_ok.escalated is True and r_ok.approved is True
    assert seen == [esc]


async def test_gate_action_countdown_wired_to_overlay_and_cancel():
    # 1. Undisturbed countdown completes and allows the action.
    queue = overlay.hub.subscribe()
    try:
        dec = SafetyDecision('countdown', 'send', 'Sending message', countdown_s=0.05)
        res = await gate_action(dec, label='Sending message', agent='Writer', agent_id='w1')
        ev1 = await asyncio.wait_for(queue.get(), timeout=1.0)
        ev2 = await asyncio.wait_for(queue.get(), timeout=1.0)
    finally:
        overlay.hub.unsubscribe(queue)

    assert res.allowed is True and res.cancelled is False
    assert ev1['kind'] == 'countdown' and ev2['kind'] == 'countdown_end'

    # 2. Cancelling via overlay.cancel_countdown aborts gate_action immediately.
    queue2 = overlay.hub.subscribe()
    try:
        dec_long = SafetyDecision('countdown', 'delete', 'Deleting item', countdown_s=5.0)
        task = asyncio.create_task(gate_action(dec_long, label='Deleting item', agent_id='w2'))
        ev_start = await asyncio.wait_for(queue2.get(), timeout=1.0)
        cid = ev_start['countdown_id']
        overlay.cancel_countdown(cid)
        res_cancel = await asyncio.wait_for(task, timeout=1.0)
    finally:
        overlay.hub.unsubscribe(queue2)

    assert res_cancel.allowed is False and res_cancel.cancelled is True and res_cancel.taken_over is False


async def test_gate_action_countdown_aborted_by_mouse_takeover():
    pos = [(100, 100)]
    held = [None]
    detector = MouseTakeoverDetector(lambda: pos[0], held_by=lambda: held[0], threshold_px=24.0)

    # Small sensor jitter (< 24px) does not trigger takeover.
    pos[0] = (105, 104)
    assert detector() is False

    # Moving mouse >= 24px during countdown immediately cancels overlay countdown.
    dec = SafetyDecision('countdown', 'send', 'Sending email', countdown_s=5.0)
    task = asyncio.create_task(gate_action(dec, takeover_check=detector, poll_s=0.02))
    await asyncio.sleep(0.05)
    pos[0] = (200, 100)  # 100px movement -> user grabbed mouse!
    res = await asyncio.wait_for(task, timeout=1.0)
    assert res.allowed is False and res.cancelled is True and res.taken_over is True
    assert overlay.hub.active_countdowns() == []

    # Desktop held_by also triggers takeover immediately.
    detector.reset()
    held[0] = 'Amos'
    res_held = await gate_action(dec, takeover_check=detector)
    assert res_held.allowed is False and res_held.taken_over is True


async def test_gate_action_injected_run_countdown_respects_takeover():
    taken = [False]

    async def slow_custom_countdown(seconds, label):
        await asyncio.sleep(seconds)
        return True

    dec = SafetyDecision('countdown', 'send', 'Publishing post', countdown_s=5.0)
    task = asyncio.create_task(
        gate_action(dec, run_countdown=slow_custom_countdown, takeover_check=lambda: taken[0], poll_s=0.02)
    )
    await asyncio.sleep(0.05)
    taken[0] = True
    res = await asyncio.wait_for(task, timeout=1.0)
    assert res.allowed is False and res.cancelled is True and res.taken_over is True
