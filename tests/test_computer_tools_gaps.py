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

    # click_element backwards-compatible default uses act_on_element -> perform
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
