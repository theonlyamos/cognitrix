"""Tests for computer-use gap closures across tools, batch, vision_loop, sandbox, and misc."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from cognitrix.computer import CONFIRMED, ActionResult, Driver, Element, Snapshot, Unsupported, WindowInfo
from cognitrix.computer.batch import SUPPORTED_ACTIONS, execute_action_plan
from cognitrix.computer.sandbox.client import RemoteDriver
from cognitrix.computer.sandbox.worker import Worker
from cognitrix.computer.vision_loop import FastHandsConfig, FastHandsRunner, VisionAction
from cognitrix.tools.misc import coords_normalized


class _RichStubBackend:
    def __init__(self):
        self.calls: list[tuple] = []
        self.clipboard = 'clip-init'
        self.win = WindowInfo(id=1, title='Notes', app='notes.exe', pid=100, rect=(100, 50, 900, 650), kind='win32')
        self.windows = [self.win]
        self.elements_list = [
            Element(role='Button', name='Save', actions=['invoke'], rect=(150, 100, 250, 140)),
            Element(role='Edit', name='Body', value='abc', actions=['set_value'], rect=(150, 160, 500, 300)),
        ]

    def list_windows(self):
        return list(self.windows)

    def window(self, window_id):
        for w in self.windows:
            if w.id == int(window_id):
                return w
        return None

    def foreground(self):
        return 1

    def launch(self, target, args=None):
        self.calls.append(('launch', target, args))
        self.windows.append(
            WindowInfo(id=2, title='Notepad', app='notepad.exe', pid=200, rect=(100, 50, 900, 650), kind='win32')
        )

    def prepare(self, window_id):
        return ''

    def capture(self, window_id):
        c = (len(self.calls) * 17) % 250
        return Image.new('RGB', (800, 600), color=(c, 255 - c, 128)), (100, 50), ''

    def elements(self, window_id):
        return list(self.elements_list)

    def element_state(self, element):
        return element

    def perform(self, element, action, value=None):
        self.calls.append(('perform', element.name, action, value))

    def focused_element(self, window_id):
        return self.elements_list[1]

    def post_click(self, window_id, x, y, button, double, *, clicks=1, modifiers=()):
        self.calls.append(('post_click', window_id, x, y, button, double, clicks, tuple(modifiers)))

    def post_move(self, window_id, x, y):
        self.calls.append(('post_move', window_id, x, y))

    def post_drag(self, window_id, from_x, from_y, to_x, to_y, button='left', duration_ms=300, steps=12):
        self.calls.append(('post_drag', window_id, from_x, from_y, to_x, to_y, button, duration_ms, steps))

    def post_mouse_button(self, window_id, action, x, y, button='left'):
        self.calls.append(('post_mouse_button', window_id, action, x, y, button))

    def post_text(self, window_id, text):
        self.calls.append(('post_text', window_id, text))

    def post_key(self, window_id, key, mods=()):
        self.calls.append(('post_key', window_id, key, tuple(mods)))

    def post_key_state(self, window_id, key, action):
        self.calls.append(('post_key_state', window_id, key, action))

    def post_scroll(self, window_id, x, y, amount, horizontal=False):
        self.calls.append(('post_scroll', window_id, x, y, amount, horizontal))

    def fingerprint(self, window_id):
        return f'fp-{len(self.calls)}'

    def give_back_focus(self, window_id):
        return True

    def manage_window(self, window_id, action, *, x=None, y=None, width=None, height=None):
        self.calls.append(('manage_window', window_id, action, x, y, width, height))
        return f'Window {action} ok.'

    def clipboard_read(self):
        self.calls.append(('clipboard_read',))
        return self.clipboard

    def clipboard_write(self, text):
        self.calls.append(('clipboard_write', text))
        self.clipboard = text

    def list_monitors(self):
        return [{'name': 'HDMI-1', 'x': 0, 'y': 0, 'width': 1920, 'height': 1080, 'primary': True}]

    def bring_to_front(self, window_id):
        return True

    def idle_seconds(self):
        return 10.0

    def cursor_pos(self):
        return (0, 0)

    def set_cursor_pos(self, x, y):
        pass

    def send_click(self, x, y, button, double, still_ok, *, clicks=1, modifiers=()):
        self.calls.append(('send_click', x, y, button, double, clicks, tuple(modifiers)))
        return True

    def send_move(self, x, y, still_ok):
        self.calls.append(('send_move', x, y))
        return True

    def send_drag(self, from_x, from_y, to_x, to_y, button, duration_ms, steps, still_ok):
        self.calls.append(('send_drag', from_x, from_y, to_x, to_y, button, duration_ms, steps))
        return True

    def send_mouse_button(self, action, x, y, button, still_ok):
        self.calls.append(('send_mouse_button', action, x, y, button))
        return True

    def send_text(self, text, still_ok):
        self.calls.append(('send_text', text))
        return True

    def send_key(self, key, mods, still_ok):
        self.calls.append(('send_key', key, tuple(mods)))
        return True

    def send_key_state(self, key, action, still_ok):
        self.calls.append(('send_key_state', key, action))
        return True

    def send_scroll(self, x, y, amount, horizontal, still_ok):
        self.calls.append(('send_scroll', x, y, amount, horizontal))
        return True


def _make_driver(backend=None):
    b = backend or _RichStubBackend()
    d = Driver(b)
    d.settle_s = 0
    return d, b


# ── 1. Window Tools (cognitrix/tools/computer.py) ─────────────────────────────


async def test_window_tools_new_and_upgraded(monkeypatch):
    from cognitrix.tools import computer as ctools

    d, b = _make_driver()
    monkeypatch.setattr(ctools, '_driver', lambda actor, computer='agent': d)
    monkeypatch.setattr(ctools, '_saved_values', lambda: ['super-secret-value'])

    # open_app with args + timeout_s
    open_res = await ctools.open_app.run(target='notepad', args='--new', timeout_s=5.0)
    assert 'window 2' in open_res.content
    assert ('launch', 'notepad', '--new') in b.calls

    # look_at_window with crop
    look_res = await ctools.look_at_window.run(window_id=1, crop=[10, 20, 200, 150])
    assert 'Window 1' in look_res.content
    assert d._snapshots[1].size == (200, 150)

    # Full look so coordinates cover elements
    await ctools.look_at_window.run(window_id=1)

    # move_mouse_in_window (with 0-1000 normalized coords)
    tok = coords_normalized.set(True)
    try:
        await ctools.move_mouse_in_window.run(window_id=1, x=500, y=500)
        assert ('post_move', 1, 500, 350) in b.calls
        await ctools.drag_in_window.run(window_id=1, from_x=250, from_y=250, to_x=750, to_y=750, button='right', duration_ms=150, steps=6)
        assert ('post_drag', 1, 300, 200, 700, 500, 'right', 150, 6) in b.calls
    finally:
        coords_normalized.reset(tok)

    # mouse_button_in_window & key_hold_in_window
    await ctools.mouse_button_in_window.run(window_id=1, action='down', x=40, y=50, button='middle')
    assert ('post_mouse_button', 1, 'down', 140, 100, 'middle') in b.calls
    await ctools.key_hold_in_window.run(window_id=1, key='shift', action='down')
    assert ('post_key_state', 1, 'shift', 'down') in b.calls

    # click_in_window upgraded: middle, clicks=3, modifiers=['ctrl']
    await ctools.click_in_window.run(window_id=1, x=40, y=50, button='middle', clicks=3, modifiers=['ctrl'])
    assert ('post_click', 1, 140, 100, 'middle', True, 3, ('ctrl',)) in b.calls

    # click_element upgraded: right-click routes to click_point on element center
    await ctools.click_element.run(window_id=1, element=0, button='right', modifiers=['shift'])
    assert ('post_click', 1, 200, 120, 'right', False, 1, ('shift',)) in b.calls

    # click_element while modifier is held routes default click through click_point instead of perform
    before_perform = len([c for c in b.calls if c[0] == 'perform'])
    await ctools.click_element.run(window_id=1, element=0)
    assert ('post_click', 1, 200, 120, 'left', False, 1, ()) in b.calls
    assert len([c for c in b.calls if c[0] == 'perform']) == before_perform

    # Release held shift -> click_element default uses act_on_element -> perform
    await ctools.key_hold_in_window.run(window_id=1, key='shift', action='up')
    await ctools.click_element.run(window_id=1, element=0)
    assert ('perform', 'Save', 'invoke', None) in b.calls

    # press_key_in_window with repeat=3
    await ctools.press_key_in_window.run(window_id=1, keys='down', repeat=3)
    assert len([c for c in b.calls if c[:3] == ('post_key', 1, 'down')]) == 3

    # scroll_window with x, y, use_screen=True
    await ctools.scroll_window.run(window_id=1, direction='right', amount=2, x=40, y=50, use_screen=True)
    assert ('send_scroll', 140, 100, 2, True) in b.calls

    # manage_window + browser actions
    mw_res = await ctools.manage_window.run(window_id=1, action='maximize')
    assert 'Window maximize ok' in mw_res.content
    assert ('manage_window', 1, 'maximize', None, None, None, None) in b.calls
    await ctools.manage_window.run(window_id=1, action='navigate', url='https://example.com')
    assert ('send_key', 'l', ('ctrl',)) in b.calls
    assert ('send_text', 'https://example.com\n') in b.calls
    await ctools.manage_window.run(window_id=1, action='back')
    assert ('send_key', 'left', ('alt',)) in b.calls

    # clipboard_read (redacts saved secrets) & clipboard_write
    b.clipboard = 'token=super-secret-value'
    clip_res = await ctools.clipboard_read.run()
    assert 'super-secret-value' not in clip_res.content
    cw_res = await ctools.clipboard_write.run(text='hello')
    assert 'Wrote 5 characters' in cw_res.content
    assert b.clipboard == 'hello'

    # list_monitors & wait_in_window
    mon_res = await ctools.list_monitors.run()
    assert 'HDMI-1 1920x1080' in mon_res.content
    w1 = await ctools.wait_in_window.run(window_id=1, ms=10)
    assert 'Waited 10ms' in w1.content
    w2 = await ctools.wait_in_window.run(window_id=1, ms=200, selector='Save')
    assert 'Wait condition met' in w2.content


# ── 2. Tool Registration ──────────────────────────────────────────────────────


def test_tool_registration_exports_desktop_and_bundle():
    import cognitrix.tools as tools_pkg
    from cognitrix.agents.base import _DESKTOP_TOOL_NAMES
    from cognitrix.swarms.tool_sets import BUNDLES

    expected_exports = {
        'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window', 'key_hold_in_window',
        'manage_window', 'clipboard_read', 'clipboard_write', 'wait_in_window', 'list_monitors',
        'mouse_move', 'mouse_drag', 'mouse_middle_click',
    }
    for name in expected_exports:
        assert hasattr(tools_pkg, name), f'{name} missing from cognitrix.tools'
        assert name in tools_pkg.__all__, f'{name} missing from cognitrix.tools.__all__'
        assert name in _DESKTOP_TOOL_NAMES, f'{name} missing from _DESKTOP_TOOL_NAMES'
        assert name.replace('_', ' ') in BUNDLES['computer'], f'{name} missing from BUNDLES["computer"]'

    for extra in ('run action plan', 'do in window', 'show on screen'):
        assert extra in BUNDLES['computer']


# ── 3. Batched Action Plans (cognitrix/computer/batch.py) ─────────────────────


def test_batch_plan_new_primitives_and_lazy_drag_coords():
    d, b = _make_driver()
    d.look(1)

    for act in ('move', 'drag', 'mouse_down', 'mouse_up', 'key_down', 'key_up', 'sleep', 'wait', 'manage_window'):
        assert act in SUPPORTED_ACTIONS

    steps = [
        {'action': 'move', 'x': 500, 'y': 500},
        {'action': 'drag', 'from_x': 250, 'from_y': 250, 'to_x': 750, 'to_y': 750, 'button': 'left', 'steps': 5},
        {'action': 'mouse_down', 'x': 100, 'y': 100, 'button': 'middle'},
        {'action': 'mouse_up', 'x': 100, 'y': 100, 'button': 'middle'},
        {'action': 'key_down', 'keys': 'shift'},
        {'action': 'key_up', 'keys': 'shift'},
        {'action': 'press_key', 'keys': 'tab', 'repeat': 2},
        {'action': 'scroll', 'direction': 'down', 'amount': 2, 'x': 500, 'y': 500},
        {'action': 'sleep', 'ms': 5},
        {'action': 'wait_for', 'ms': 5},
        {'action': 'manage_window', 'window_action': 'focus'},
    ]
    plan = execute_action_plan(
        d,
        1,
        steps,
        pacing='fast',
        resolve_point=lambda x, y: (float(x) / 1000 * 800, float(y) / 1000 * 600),
    )
    assert plan.ok is True, plan.stopped_reason
    assert plan.steps_completed == len(steps)
    assert ('post_move', 1, 500, 350) in b.calls
    assert ('post_drag', 1, 300, 200, 700, 500, 'left', 300, 5) in b.calls
    assert ('post_mouse_button', 1, 'down', 180, 110, 'middle') in b.calls
    assert ('post_mouse_button', 1, 'up', 180, 110, 'middle') in b.calls
    assert ('post_key_state', 1, 'shift', 'down') in b.calls
    assert ('post_key_state', 1, 'shift', 'up') in b.calls
    assert ('manage_window', 1, 'focus', None, None, None, None) in b.calls


# ── 4. Fast-Hands Vision Loop (cognitrix/computer/vision_loop.py) ─────────────


async def test_vision_loop_new_actions_and_kwargs():
    d, b = _make_driver()

    decisions = iter([
        '{"action": "move", "x": 100, "y": 120}',
        '{"action": "drag", "from_x": 100, "from_y": 120, "to_x": 200, "to_y": 220, "steps": 4}',
        '{"action": "click", "x": 50, "y": 60, "button": "middle", "clicks": 3, "modifiers": ["ctrl"]}',
        '{"action": "press_key", "keys": "down", "repeat": 2}',
        '{"action": "scroll", "direction": "left", "amount": 2, "x": 50, "y": 60}',
        '{"action": "wait", "ms": 5}',
        '{"action": "done", "summary": "all primitives worked"}',
    ])

    async def fake_caller(_obs):
        return next(decisions)

    runner = FastHandsRunner(config=FastHandsConfig(max_steps=10, pacing='fast', stuck_threshold=10))
    res = await runner.run(d, 1, 'test new primitives', vision_caller=fake_caller)
    assert res.status == 'done', f'{res.escalation_reason} | steps={res.steps}'
    assert res.summary == 'all primitives worked'
    assert ('post_move', 1, 200, 170) in b.calls
    assert ('post_drag', 1, 225, 200, 350, 325, 'left', 300, 4) in b.calls
    assert ('post_click', 1, 162, 125, 'middle', True, 3, ('ctrl',)) in b.calls
    assert ('post_scroll', 1, 162, 125, -2, True) in b.calls

    # Validation checks on VisionAction.from_dict
    with pytest.raises(ValueError):
        VisionAction.from_dict({'action': 'move', 'x': 10})
    with pytest.raises(ValueError):
        VisionAction.from_dict({'action': 'drag', 'from_x': 1, 'from_y': 2})


# ── 5. Sandbox Worker & Client ────────────────────────────────────────────────


def test_sandbox_worker_and_remote_driver_round_trip():
    d, b = _make_driver()
    worker = Worker(d)

    for method in (
        'move_pointer', 'drag', 'mouse_button', 'key_hold', 'manage_window',
        'clipboard_read', 'clipboard_write', 'list_monitors', 'run_action_plan',
    ):
        assert method in Worker.METHODS

    class _FakeBox:
        def request(self, method, path, body=None, timeout=None):
            assert method == 'POST'
            return worker.call(body['method'], body.get('args') or {}, body.get('actor'))

        def desktop(self, name):
            return {'name': name, 'held_by': None}

    rd = RemoteDriver(_FakeBox(), 'desk-1')
    _, snap, _, _ = rd.look(1)
    assert snap.size == (800, 600)

    # Crop via RemoteDriver
    img_crop, snap_crop, _, _ = rd.look(1, crop=(10, 20, 100, 80))
    assert img_crop.size == (100, 80)
    assert snap_crop.size == (100, 80)

    rd.look(1)
    assert rd.move_pointer(1, 50, 60).status == CONFIRMED
    assert rd.drag(1, 10, 20, 30, 40, steps=4).status == CONFIRMED
    assert rd.mouse_button(1, 'down', 10, 20, button='right').status == CONFIRMED
    assert rd.key_hold(1, 'ctrl', 'down').status == CONFIRMED
    assert rd.click_point(1, 10, 20, button='middle', clicks=3, modifiers=['shift']).status == CONFIRMED
    assert rd.press_key(1, 'tab', repeat=2).status == CONFIRMED
    assert rd.scroll(1, 'right', 2, x=10, y=20, use_screen=True).status == CONFIRMED

    assert rd.clipboard_write('remote-clip').status == CONFIRMED
    assert rd.clipboard_read() == 'remote-clip'
    assert rd.list_monitors()[0]['name'] == 'HDMI-1'

    plan = rd.run_action_plan(1, [{'action': 'move', 'x': 20, 'y': 30}, {'action': 'sleep', 'ms': 5}])
    assert plan.ok is True
    assert plan.steps_completed == 2

    # manage_window invalidates client snapshot
    assert rd.manage_window(1, 'resize', width=640, height=480).status == CONFIRMED
    assert 1 not in rd._snapshots

    # Fallback when talking to an older worker without run_action_plan
    class _OldBox(_FakeBox):
        def request(self, method, path, body=None, timeout=None):
            if body['method'] == 'run_action_plan':
                return {'ok': False, 'error': 'bad_method', 'message': 'unknown'}
            return super().request(method, path, body, timeout)

    rd_old = RemoteDriver(_OldBox(), 'desk-1')
    rd_old.look(1)
    fallback_plan = rd_old.run_action_plan(1, [{'action': 'move', 'x': 20, 'y': 30}])
    assert fallback_plan.ok is True


# ── 6. Legacy Full-Screen Tools (cognitrix/tools/misc.py) ─────────────────────


async def test_legacy_misc_tools_new_primitives_and_safety(monkeypatch):
    from cognitrix.tools import misc as mtools

    fake_pg = MagicMock()
    monkeypatch.setattr(mtools, '_pyautogui', lambda: fake_pg)
    monkeypatch.setattr(mtools, '_screen_refusal', lambda computer: None)

    r_move = await mtools.mouse_move.run(x=10, y=20, computer='person')
    assert 'Moved mouse' in r_move.content
    fake_pg.moveTo.assert_called()

    r_drag = await mtools.mouse_drag.run(from_x=10, from_y=20, to_x=50, to_y=60, button='right', duration_ms=200, computer='person')
    assert 'Dragged right' in r_drag.content
    fake_pg.dragTo.assert_called()

    r_mid = await mtools.mouse_middle_click.run(x=15, y=25, computer='person')
    assert 'Middle-clicked' in r_mid.content
    fake_pg.middleClick.assert_called()

    await mtools.mouse_scroll.run(x=10, y=20, amount=3, direction='left', computer='person')
    fake_pg.hscroll.assert_called_with(-3, x=10, y=20)

    # Safety gating blocks raw secret typing
    res = await mtools.text_input.run(text='ghp_1234567890123456789012345', computer='person')
    assert res.outcome is not None and res.outcome.status == 'error'
    assert res.outcome.error.code == 'safety_blocked'

    # Safety gating escalates (fail-closed) on shift+delete
    res_esc = await mtools.hot_key.run(hotkeys=['shift', 'delete'], computer='person')
    assert res_esc.outcome is not None and res_esc.outcome.status == 'error'
    assert res_esc.outcome.error.code == 'safety_escalated'


# ---------------------------------------------------------------------------
# PR #369 Audit Fix Regression Tests (Slice 2)
# ---------------------------------------------------------------------------


def test_p0_destructive_ops_and_apps_coverage(monkeypatch):
    from cognitrix.computer import apps
    from cognitrix.safety import destructive_ops as dops

    for name in (
        'mouse_middle_click', 'mouse_move', 'mouse_drag', 'move_mouse_in_window',
        'drag_in_window', 'mouse_button_in_window', 'key_hold_in_window',
        'manage_window', 'clipboard_read', 'clipboard_write', 'upload_file',
    ):
        assert name in dops._DESKTOP_CONTROL
    for name in (
        'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window', 'key_hold_in_window',
        'manage_window', 'clipboard_read', 'clipboard_write', 'wait_in_window', 'list_monitors',
        'upload_file',
    ):
        assert name in dops._SANDBOX_WINDOW_TOOLS
    for name in (
        'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window', 'key_hold_in_window',
        'manage_window', 'wait_in_window', 'upload_file',
    ):
        assert name in dops._BROWSER_WINDOW_TOOLS
    for name in (
        'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window',
        'key_hold_in_window', 'manage_window',
    ):
        assert name in apps.ACTION_TOOLS

    assert apps.uses_screen_param({'window_id': 1, 'action': 'navigate', 'url': 'https://example.com'}) is True
    assert apps.uses_screen_param({'window_id': 1, 'action': 'reload'}) is True
    assert apps.uses_screen_param({'window_id': 1, 'action': 'focus'}) is False
    assert apps.uses_screen_param({'steps': [{'action': 'manage_window', 'window_action': 'back'}]}) is True

    monkeypatch.setattr(dops, '_sandboxed_computer', lambda: False)
    monkeypatch.setattr(dops, '_in_browser_turn', lambda *_a, **_kw: False)
    monkeypatch.setattr(dops, '_in_own_app', lambda *_a, **_kw: False)
    risk = dops.DestructiveOpDetector().analyze('manage_window', {'window_id': 1, 'action': 'navigate', 'url': 'https://a.test'})
    assert 'screen_takeover' in risk.categories


async def test_p0_upload_file_always_asks_and_validates(monkeypatch):
    import cognitrix.tools as tools_pkg
    from cognitrix.agents.base import _DESKTOP_TOOL_NAMES
    from cognitrix.safety import destructive_ops as dops
    from cognitrix.safety.approval_gate import ALWAYS_ASK_CATEGORIES
    from cognitrix.swarms.tool_sets import BUNDLES
    from cognitrix.tools import computer as ctools

    assert hasattr(tools_pkg, 'upload_file')
    assert 'upload_file' in tools_pkg.__all__
    assert 'upload_file' in _DESKTOP_TOOL_NAMES
    assert 'upload file' in BUNDLES['computer']

    bad = await ctools.upload_file.run(window_id=1, files=[], approved=True)
    assert bad.outcome.error.code == 'invalid_arguments'

    unapproved = await ctools.upload_file.run(window_id=1, files=['/tmp/a.txt'])
    assert unapproved.outcome.error.code == 'approval_required'

    desktop_fail = await ctools.upload_file.run(window_id=1, files=['/tmp/a.txt'], approved=True)
    assert desktop_fail.outcome.error.code == 'unsupported'

    # Even in sandbox or browser turn, upload_file MUST always ask with browser_commit
    monkeypatch.setattr(dops, '_sandboxed_computer', lambda: True)
    monkeypatch.setattr(dops, '_in_browser_turn', lambda *_a, **_kw: True)
    monkeypatch.setattr('cognitrix.browser.act.checked_in_browser', lambda *_a, **_kw: None)
    risk = dops.DestructiveOpDetector().analyze(
        'upload_file', {'window_id': 7, 'files': ['/tmp/secret.pdf', '/tmp/b.png']}
    )
    assert risk.risk_level == dops.RiskLevel.HIGH
    assert 'browser_commit' in risk.categories
    assert set(risk.categories) & ALWAYS_ASK_CATEGORIES
    assert '/tmp/secret.pdf' in risk.details
    assert 'window 7' in risk.details


def test_p1_legacy_safety_gate_passes_takeover_check(monkeypatch):
    from cognitrix.computer import safety
    from cognitrix.tools import misc as mtools

    fake_pg = MagicMock()
    fake_pg.position.return_value = (100, 200)
    monkeypatch.setattr(mtools, '_pyautogui', lambda: fake_pg)
    monkeypatch.setattr(
        safety,
        'evaluate_action',
        lambda *a, **kw: safety.SafetyDecision(verdict='countdown', reason='send', category='send', countdown_s=1.0),
    )

    captured = {}

    async def fake_gate(decision, **kwargs):
        captured.update(kwargs)
        return safety.GateResult(allowed=True, verdict='countdown', decision=decision, reason='ok')

    monkeypatch.setattr(safety, 'gate_action', fake_gate)
    import importlib; monkeypatch.setattr(importlib.import_module('cognitrix.tools.tool'), 'run_on_calling_loop', lambda coro, timeout=30.0: asyncio.run(coro))

    res = mtools._legacy_safety_gate('mouse_click', point=(10, 20), approved=False)
    assert res is None
    assert isinstance(captured.get('takeover_check'), safety.MouseTakeoverDetector)


async def test_p1_wait_in_window_masks_elements_and_interruptible_sleep(monkeypatch):
    from cognitrix.tools import computer as ctools

    d, b = _make_driver()
    b.elements_list[0].name = 'Secret super-secret-value'
    monkeypatch.setattr(ctools, '_driver', lambda actor, computer='agent': d)
    monkeypatch.setattr(ctools, '_saved_values', lambda: ['super-secret-value'])

    # Secret should be masked before wait_for matches, so waiting for the secret fails
    res = await ctools.wait_in_window.run(window_id=1, ms=20, selector='super-secret-value')
    assert res.outcome.status == 'error'

    # Plain delay polls _check_stopped during chunked sleep
    checks = {'n': 0}

    def fake_stopped():
        checks['n'] += 1
        if checks['n'] >= 2:
            raise RuntimeError('stopped-mid-wait')

    d._check_stopped = fake_stopped
    with pytest.raises(RuntimeError, match='stopped-mid-wait'):
        await ctools.wait_in_window.run(window_id=1, ms=120)


def test_p1_evidence_and_timing_coverage():
    from cognitrix.computer import timing
    from cognitrix.tasks import evidence

    for act in ('drag in window', 'mouse button in window', 'key hold in window', 'manage window', 'clipboard write', 'upload file'):
        assert act in evidence.SCREEN_ACTIONS
    for rd in ('move mouse in window', 'clipboard read', 'list monitors', 'wait in window'):
        assert rd in evidence.SCREEN_READS

    for title in (
        'Move Mouse In Window', 'Drag In Window', 'Mouse Button In Window', 'Key Hold In Window',
        'Manage Window', 'Clipboard Read', 'Clipboard Write', 'Wait In Window', 'List Monitors', 'Upload File',
    ):
        assert title in timing.COMPUTER_TOOLS
    assert 'Run Action Plan' not in timing._LOCAL_ONLY_TOOLS


def test_p1_vision_loop_denorm_drag_and_skip_manage_window():
    from cognitrix.computer.vision_loop import _denormalize_action_coords

    snap = Snapshot(id='s1', window_id=1, elements=[], origin=(0, 0), size=(800, 600), scale=1.0)
    drag_act = VisionAction(action='drag', from_x=500, from_y=250, to_x=750, to_y=500)
    out_drag = _denormalize_action_coords(drag_act, snap, (800, 600), normalized=True)
    assert (out_drag.from_x, out_drag.from_y, out_drag.to_x, out_drag.to_y) == (400.0, 150.0, 600.0, 300.0)

    batch_act = VisionAction(
        action='batch',
        steps=[
            {'action': 'drag', 'from_x': 500, 'from_y': 500, 'to_x': 250, 'to_y': 250},
            {'action': 'manage_window', 'window_action': 'move', 'x': 120, 'y': 80},
        ],
    )
    out_batch = _denormalize_action_coords(batch_act, snap, (800, 600), normalized=True)
    assert out_batch.steps[0]['from_x'] == 400.0 and out_batch.steps[0]['to_y'] == 150.0
    assert out_batch.steps[1]['x'] == 120 and out_batch.steps[1]['y'] == 80


async def test_p1_non_default_click_on_element_and_fail_closed(monkeypatch):
    from cognitrix.tools import computer as ctools

    d, b = _make_driver()
    monkeypatch.setattr(ctools, '_driver', lambda actor, computer='agent': d)

    # Without snapshot, non-default click_element must fail explicitly (not fall back to act_on_element)
    fail_res = await ctools.click_element.run(window_id=1, element=0, button='right')
    assert fail_res.outcome.status == 'error'
    assert not any(c[0] == 'perform' for c in b.calls)

    # With snapshot, batch click with non-default button routes to click_point at element center
    d.look(1)
    plan = execute_action_plan(d, 1, [{'action': 'click', 'element': 0, 'button': 'right', 'modifiers': ['ctrl']}])
    assert plan.ok
    assert any(c[0] == 'post_click' and c[4] == 'right' and c[7] == ('ctrl',) for c in b.calls)


async def test_p1_manage_window_navigation_and_handle_dialog(monkeypatch):
    from cognitrix.computer import FAILED
    from cognitrix.computer.batch import manage_window_navigation
    from cognitrix.tools import computer as ctools

    d, b = _make_driver()
    monkeypatch.setattr(ctools, '_driver', lambda actor, computer='agent': d)

    # handle_dialog on desktop returns unsupported
    dlg_res = await ctools.manage_window.run(window_id=1, action='handle_dialog', accept=True, prompt_text='ok')
    assert dlg_res.outcome.error.code == 'unsupported'

    # run_action_plan rejects {{secret:...}} in step url
    sec_res = await ctools.run_action_plan.run(
        window_id=1,
        steps=[{'action': 'manage_window', 'window_action': 'navigate', 'url': 'https://x.test?pw={{secret:foo}}'}],
    )
    assert sec_res.outcome.error.code == 'sign_in'

    # manage_window_navigation checks press_key failure before calling type_text
    calls_before = len(b.calls)
    monkeypatch.setattr(d, 'press_key', lambda *a, **kw: ActionResult(FAILED, 'key failed'))
    nav_res = manage_window_navigation(d, 1, 'navigate', url='https://example.com')
    assert nav_res.status == FAILED
    assert not any(c[0] in ('post_text', 'send_text') for c in b.calls[calls_before:])


def test_p2_batch_release_holds_on_failure_and_wait_for_ms():
    d, b = _make_driver()
    d.look(1)
    released = {'called': False}
    d._release_screen_holds = lambda restore=True: released.__setitem__('called', restore)

    plan = execute_action_plan(
        d,
        1,
        [
            {'action': 'mouse_down', 'x': 100, 'y': 100, 'button': 'left'},
            {'action': 'key_down', 'keys': 'shift'},
            {'action': 'click', 'name': 'NonExistentButton'},
        ],
    )
    assert not plan.ok
    assert released['called'] is True
    assert any(c[0] == 'post_mouse_button' and c[2] == 'up' for c in b.calls)
    assert any(c[0] == 'post_key_state' and c[3] == 'up' for c in b.calls)

    # _run_wait_for uses step.ms when timeout_ms is None
    plan2 = execute_action_plan(d, 1, [{'action': 'wait_for', 'name': 'Save', 'ms': 50}])
    assert plan2.ok


@pytest.mark.asyncio
async def test_vision_batch_safety_propagates_held_keys_for_shift_delete():
    from cognitrix.computer import vision_loop as vl

    class _FakeDriver:
        def __init__(self, held=()):
            self._held = tuple(held)
            self._snapshots = {}

        def held_keys(self):
            return self._held

    # 1. Initial batch evaluation catches Shift held in step 0 + Delete in step 1
    batch_action = vl.VisionAction(
        action='batch',
        steps=[
            {'action': 'key_down', 'key': 'shift', 'use_screen': True},
            {'action': 'press_key', 'key': 'delete', 'use_screen': True},
        ],
    )
    kind, reason = await vl._evaluate_action_safety(
        action=batch_action,
        raw_elements=[],
        snap=None,
        window_id=1,
        window_title='Files',
        driver=_FakeDriver(),
        safety_check=None,
        stop_check=None,
        poll_s=0.05,
    )
    assert kind == 'escalate'
    assert 'Shift+Delete' in reason

    # 2. Single-step evaluation passes driver.held_keys() into evaluate_action
    single_delete = vl.VisionAction(action='press_key', keys='delete', use_screen=True)
    kind2, reason2 = await vl._evaluate_action_safety(
        action=single_delete,
        raw_elements=[],
        snap=None,
        window_id=1,
        window_title='Files',
        driver=_FakeDriver(held=('shift',)),
        safety_check=None,
        stop_check=None,
        poll_s=0.05,
    )
    assert kind2 == 'escalate'
    assert 'Shift+Delete' in reason2


def test_safety_key_down_enter_escalates_on_checkout_and_remote_driver_held_keys(monkeypatch):
    from cognitrix.computer import safety
    from cognitrix.computer.sandbox.worker import Worker
    from cognitrix.tools import computer as ctools

    dec = safety.evaluate_action(
        'key_down',
        text='enter',
        window_title='Checkout',
        url='https://shop.example/checkout',
    )
    assert dec.verdict == 'escalate'
    assert dec.matched_rule == 'payment_checkout_commit'

    # RemoteDriver exposes worker held_keys() to _safety_gate
    b = _RichStubBackend()
    drv = Driver(b, sandbox=True)
    worker = Worker(drv)

    class _Box:
        def request(self, method, path, body=None, timeout=None):
            return worker.call(body['method'], body.get('args') or {}, body.get('actor'))

        def desktop(self, name):
            return {'name': name, 'held_by': None}

    remote = RemoteDriver(_Box(), 'desk-1')
    remote.key_hold(1, 'shift', 'down')
    assert remote.held_keys() == ('shift',)

    # Even if key_hold ran directly on the worker, remote.held_keys() reads authoritative worker state.
    worker.key_hold(1, 'shift', 'up')
    assert remote.held_keys() == ()
    worker.key_hold(1, 'shift', 'down')
    assert remote.held_keys() == ('shift',)

    escalated = []

    async def _fake_gate(d, **kw):
        escalated.append(d)
        return SimpleNamespace(allowed=False, verdict='escalate', cancelled=True, reason='Needs approval')

    monkeypatch.setattr(safety, 'gate_action', _fake_gate)
    outcome = ctools._safety_gate(remote, 1, 'press_key', text='delete')
    assert outcome is not None
    assert escalated and escalated[0].matched_rule == 'shift_delete'
