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


# ── Audit Regressions: H1, H2, H3, M9, M12b, L2, L6 ──────────────────────


def test_destructive_ops_browser_turn_split_and_nested_use_screen(monkeypatch):
    from cognitrix.computer import WindowInfo, apps
    from cognitrix.safety.destructive_ops import (
        _BROWSER_WINDOW_TOOLS,
        DestructiveOpDetector,
        RiskLevel,
        uses_screen_param,
    )

    detector = DestructiveOpDetector()
    assert 'click_element' in _BROWSER_WINDOW_TOOLS and 'run_page_script' in _BROWSER_WINDOW_TOOLS
    assert 'run_action_plan' not in _BROWSER_WINDOW_TOOLS and 'do_in_window' not in _BROWSER_WINDOW_TOOLS

    # H1: During a linked-browser turn, run_action_plan & do_in_window never get browser_tab LOW approval bypass.
    monkeypatch.setattr('cognitrix.safety.destructive_ops._in_browser_turn', lambda name='', params=None: True)
    monkeypatch.setattr('cognitrix.safety.destructive_ops._sandboxed_computer', lambda: True)
    monkeypatch.setattr('cognitrix.browser.act.checked_in_browser', lambda *a, **k: None)
    monkeypatch.setattr('cognitrix.browser.act.waiting_step', lambda *a, **k: None)

    r_click = detector.analyze('click_element', {'window_id': 1, 'element': 0})
    assert r_click.risk_level is RiskLevel.LOW and 'browser_tab' in r_click.categories

    for tool_name in ('run_action_plan', 'do_in_window'):
        r_person = detector.analyze(tool_name, {'window_id': 1, 'computer': 'person'})
        assert r_person.risk_level is RiskLevel.MEDIUM and 'desktop_control' in r_person.categories

    monkeypatch.setattr('cognitrix.safety.destructive_ops._sandboxed_computer', lambda: False)
    for tool_name in ('run_action_plan', 'do_in_window'):
        r_local = detector.analyze(tool_name, {'window_id': 1})
        assert r_local.risk_level is RiskLevel.MEDIUM and 'desktop_control' in r_local.categories

    # H2: Nested per-step use_screen triggers screen_takeover and disables per-app background allow.
    assert uses_screen_param({'use_screen': True}) is True
    assert uses_screen_param({'use_screen': 'false'}) is False
    assert uses_screen_param({'steps': [{'action': 'click', 'element': 0, 'use_screen': True}]}) is True
    assert uses_screen_param({'steps': [{'action': 'click', 'element': 0, 'use_screen': 'true'}]}) is True
    assert uses_screen_param({'steps': [{'action': 'click', 'element': 0, 'use_screen': 'false'}]}) is False

    r_takeover = detector.analyze(
        'run_action_plan',
        {
            'window_id': 7,
            'computer': 'person',
            'steps': [{'action': 'click', 'element': 0, 'use_screen': True}],
        },
    )
    assert r_takeover.risk_level is RiskLevel.MEDIUM and 'screen_takeover' in r_takeover.categories

    r_bg = detector.analyze(
        'run_action_plan',
        {
            'window_id': 7,
            'computer': 'person',
            'steps': [{'action': 'click', 'element': 0, 'use_screen': 'false'}],
        },
    )
    assert 'screen_takeover' not in r_bg.categories

    class StubDriver:
        class backend:
            @staticmethod
            def window(wid):
                return WindowInfo(7, 'Notes', 'notepad.exe', 10) if wid == 7 else None

    monkeypatch.setattr('cognitrix.computer.sandbox.client.sandbox_mode', lambda: None)
    monkeypatch.setattr('cognitrix.computer.get_driver', lambda: StubDriver())
    assert apps.app_of_call(
        'run_action_plan',
        {'window_id': 7, 'steps': [{'action': 'click', 'element': 0, 'use_screen': True}]},
    ) is None
    assert apps.app_of_call(
        'run_action_plan',
        {'window_id': 7, 'steps': [{'action': 'click', 'element': 0, 'use_screen': False}]},
    ) == 'notepad.exe'


async def test_remote_driver_focused_safety_press_key_and_sandbox_takeover(monkeypatch):
    from cognitrix.computer import Driver, WindowInfo
    from cognitrix.computer.sandbox.client import RemoteDriver
    from cognitrix.computer.sandbox.worker import Worker
    from cognitrix.tools import computer as computer_tools
    from tests.test_computer_act_observe import ObserveFakeBackend

    backend = ObserveFakeBackend()
    backend.windows[10] = WindowInfo(10, 'Account', 'demo.exe', 20, rect=(0, 0, 800, 600))
    backend.trees[10] = [
        Element('password text', 'Password', value='', actions=['set_value'], rect=(20, 20, 260, 50)),
        Element('Button', 'Pay $49.00', actions=['invoke'], rect=(20, 80, 180, 120)),
        Element('Button', 'Send Email', actions=['invoke'], rect=(20, 140, 180, 180)),
    ]
    backend.focused[10] = 'Password'
    sandboxed = Driver(backend, sandbox=True)
    sandboxed.settle_s = 0
    worker = Worker(sandboxed)

    class Box:
        def request(self, method, path, body=None, timeout=None):
            return worker.call(body['method'], body.get('args') or {}, body.get('actor'))

        def desktop(self, name):
            return {'name': name}

    remote = RemoteDriver(Box(), 'agent-safe')
    remote.look(10)
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': remote)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])

    # H3: _RemoteBackend.focused_element detects focused Password field -> raw typing blocked!
    r_pw = await computer_tools.set_text.run(window_id=10, text='hunter2-raw')
    assert r_pw.outcome is not None and r_pw.outcome.error is not None
    assert r_pw.outcome.error.code == 'safety_blocked'

    r_type_pw = await computer_tools.type_in_window.run(window_id=10, text='hunter2-raw')
    assert r_type_pw.outcome is not None and r_type_pw.outcome.error is not None
    assert r_type_pw.outcome.error.code == 'safety_blocked'

    # H3: press_key_in_window passes focused element -> Enter on focused Pay button escalates!
    backend.focused[10] = 'Pay $49.00'
    r_enter_pay = await computer_tools.press_key_in_window.run(window_id=10, keys='enter')
    assert r_enter_pay.outcome is not None and r_enter_pay.outcome.error is not None
    assert r_enter_pay.outcome.error.code == 'safety_escalated'
    assert 'no approver is configured' not in r_enter_pay.content.lower()

    # Navigation key (Tab) moving away from focused Pay button is still allowed.
    r_tab = await computer_tools.press_key_in_window.run(window_id=10, keys='tab', observe=False)
    assert r_tab.outcome is not None and r_tab.outcome.status == 'success'

    # H3: RemoteDriver.held_by aborts countdown in sandbox mode.
    backend.focused[10] = None
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue = overlay.hub.subscribe()
    try:
        task = asyncio.create_task(computer_tools.click_element.run(window_id=10, element=2, observe=False))
        ev = await asyncio.wait_for(queue.get(), timeout=2.0)
        assert ev['kind'] == 'countdown'
        sandboxed.hold('Amos')
        r_held = await asyncio.wait_for(task, timeout=2.0)
    finally:
        sandboxed.release()
        overlay.hub.unsubscribe(queue)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)
    assert r_held.outcome is not None and r_held.outcome.error is not None
    assert r_held.outcome.error.code == 'safety_cancelled'


async def test_safety_gate_m9_honors_explicit_approval_and_actionable_message(monkeypatch):
    from cognitrix.computer import Driver, WindowInfo
    from cognitrix.tools import computer as computer_tools
    from tests.test_computer_act_observe import ObserveFakeBackend

    backend = ObserveFakeBackend()
    backend.windows[10] = WindowInfo(10, 'Checkout', 'demo.exe', 20, rect=(0, 0, 800, 600))
    backend.trees[10] = [
        Element('Button', 'Pay $49.00', actions=['invoke'], rect=(20, 80, 180, 120)),
        Element('password text', 'Password', value='', actions=['set_value'], rect=(20, 140, 260, 170)),
    ]
    clicked = []
    backend.effects[(10, 'Pay $49.00')] = lambda: clicked.append('paid')
    driver = Driver(backend)
    driver.settle_s = 0
    driver.look(10)
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])

    # Without explicit approval: fail closed with actionable message (not 'no approver is configured').
    r_denied = await computer_tools.click_element.run(window_id=10, element=0, observe=False)
    assert r_denied.outcome is not None and r_denied.outcome.error.code == 'safety_escalated'
    assert 'no approver is configured' not in r_denied.content.lower()
    assert 'human approval' in r_denied.content.lower()
    assert clicked == []

    # With explicit person approval (injected by agent loop as internal param): allowed!
    assert 'approved' in computer_tools.click_element.internal_params
    assert 'approved' not in computer_tools.click_element.parameters
    r_ok = await computer_tools.click_element.run(window_id=10, element=0, observe=False, approved=True)
    assert r_ok.outcome is not None and r_ok.outcome.status == 'success'
    assert clicked == ['paid']

    # Hard block (raw secret typing into password field) stays blocked even when approved=True.
    r_still_blocked = await computer_tools.set_text.run(
        window_id=10, text='raw-secret', element=1, observe=False, approved=True
    )
    assert r_still_blocked.outcome is not None and r_still_blocked.outcome.error.code == 'safety_blocked'


async def test_eval_takeover_runs_sync_check_off_event_loop():
    import threading

    main_tid = threading.get_ident()
    check_tids: list[int] = []

    def sync_check():
        check_tids.append(threading.get_ident())
        return True

    dec = SafetyDecision('allow', 'benign', 'ok')
    res = await gate_action(dec, takeover_check=sync_check)
    assert res.allowed is False and res.taken_over is True
    assert check_tids and check_tids[0] != main_tid


def test_safety_l2_gitguardian_fp_and_l6_regressions():
    # L2: no `el_type == 'password'` literal comparison; password input type still detected via _PASSWORD_ROLES.
    src = Path('cognitrix/computer/safety.py').read_text(encoding='utf-8')
    assert "el_type == 'password'" not in src
    d_pw = evaluate_action('click', element={'role': 'input', 'name': 'Secret', 'type': 'password'})
    assert d_pw.verdict == 'escalate' and d_pw.matched_rule == 'password_field'

    # L6: _PASSWORD_MANAGER_RE matches URL in context_text even with generic window title.
    d_url = evaluate_action('click', label='Unlock', window_title='My Vault', url='https://vault.bitwarden.com/#/vault')
    assert d_url.verdict == 'block' and d_url.matched_rule == 'password_manager_window'

    # L6: key:return on payment/checkout context triggers payment_checkout_commit.
    d_ret = evaluate_action('key:return', window_title='Stripe Checkout')
    assert d_ret.verdict == 'escalate' and d_ret.matched_rule == 'payment_checkout_commit'


def test_safety_pr369_audit_regressions():
    # P1-3: is_enter_key covers key_hold_in_window, key_hold, key_press, hot_key via _is_key_action.
    for act in ('key_hold_in_window', 'key_hold', 'key_press', 'hot_key'):
        d = evaluate_action(act, text='enter', window_title='Stripe Checkout')
        assert d.verdict == 'escalate' and d.matched_rule == 'payment_checkout_commit', act
    d_ret = evaluate_action('key_hold', text='return', window_title='Billing')
    assert d_ret.verdict == 'escalate' and d_ret.matched_rule == 'payment_checkout_commit'

    # P1-4: window:move must not short-circuit _READ_ONLY_ACTIONS and bypass password-manager block.
    d_wmove = evaluate_action('window:move', window_title='1Password Vault')
    assert d_wmove.verdict == 'block' and d_wmove.matched_rule == 'password_manager_window'

    # P1-10: wait, sleep, wait_for are read-only actions.
    for ro in ('wait', 'sleep', 'wait_for'):
        d_ro = evaluate_action(ro, window_title='1Password Vault')
        assert d_ro.verdict == 'allow' and d_ro.matched_rule == 'read_only', ro

    # P2-12: held_keys combines with text into key_combo.
    d_held_del = evaluate_action('press_key', text='delete', held_keys=('shift',))
    assert d_held_del.verdict == 'escalate' and d_held_del.matched_rule == 'shift_delete'

    d_held_send = evaluate_action('press_key', text='enter', held_keys=('ctrl',), window_title='Compose - Gmail')
    assert d_held_send.verdict == 'countdown' and d_held_send.matched_rule == 'send_shortcut'
