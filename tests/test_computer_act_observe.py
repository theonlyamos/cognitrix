"""Tests for ActionPacing, accessibility diffs, change-detection settle wait,
and act-and-observe actions (Driver + multimodal computer tools + sign-in masking)."""
from __future__ import annotations

import base64
import io
import pathlib
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from cognitrix.computer import (
    CONFIRMED,
    UNVERIFIED,
    ActionResult,
    Driver,
    Element,
    Stale,
    WindowInfo,
    fingerprint_of,
)
from cognitrix.computer.diff import diff_elements, format_diff
from cognitrix.computer.pacing import (
    BALANCED,
    DELIBERATE,
    FAST,
    PacingProfile,
    current_pacing,
    normalize_pacing,
    turn_action_pacing,
    use_pacing,
)
from cognitrix.credentials import Resolver
from cognitrix.tools import computer as tools
from cognitrix.tools import misc


class ObserveFakeBackend:
    """Fake backend supporting dynamic UI mutations, focus changes, and delayed settles."""

    def __init__(self):
        self.windows = {
            1: WindowInfo(1, 'Demo App', 'demo.exe', 10, rect=(0, 0, 1600, 1000)),
            2: WindowInfo(2, 'Notes', 'notepad.exe', 11, rect=(0, 0, 800, 600)),
            7: WindowInfo(7, 'Sign in', 'chromium', 12, rect=(0, 0, 800, 600), kind='chromium'),
        }
        self.trees = {
            1: [
                Element('Button', 'Open Modal', actions=['invoke'], rect=(20, 20, 140, 60)),
                Element('Text', 'Status: idle', rect=(20, 80, 240, 110)),
                Element('Button', 'Mute', actions=['toggle'], state={'toggled': 'off'}, rect=(200, 20, 300, 60)),
            ],
            2: [
                Element('Document', 'Editor', value='', actions=['set_value'], rect=(10, 10, 780, 580)),
                Element('Button', 'Save', actions=['invoke'], accelerator='Ctrl+S', rect=(10, 550, 90, 590)),
            ],
            7: [
                Element('entry', 'Address and search bar', value='https://github.com/login', rect=(0, 0, 800, 30)),
                Element(
                    'entry',
                    'Email',
                    value='',
                    actions=['set_value'],
                    rect=(100, 100, 400, 130),
                    state={'_page_url': 'https://github.com/login', '_top_url': 'https://github.com/login'},
                ),
                Element(
                    'password text',
                    'Password',
                    value='',
                    actions=['set_value'],
                    rect=(100, 150, 400, 180),
                    state={'_page_url': 'https://github.com/login', '_top_url': 'https://github.com/login'},
                ),
                Element(
                    'entry',
                    'API key',
                    value='glpat-not-for-browsers-abcdef'[:20],
                    rect=(100, 200, 400, 230),
                    state={'_page_url': 'https://github.com/login', '_top_url': 'https://github.com/login'},
                ),
                Element('Button', 'Next', actions=['invoke'], rect=(100, 260, 220, 300)),
            ],
        }
        self.focused: dict[int, str | None] = {1: None, 2: 'Editor', 7: None}
        self.fg = 99
        self.effects: dict[tuple[int, str], object] = {}
        self.posted: list[tuple] = []
        self.screen_clicks: list[tuple] = []

    def list_windows(self):
        return list(self.windows.values())

    def window(self, wid):
        return self.windows.get(wid)

    def foreground(self):
        return self.fg

    def prepare(self, wid):
        return ''

    def capture(self, wid):
        w = self.windows[wid]
        img = Image.new('RGB', (w.rect[2] - w.rect[0], w.rect[3] - w.rect[1]), (255, 255, 255))
        return img, w.rect[:2], ''

    def elements(self, wid):
        return [
            Element(
                e.role,
                e.name,
                e.value,
                e.enabled,
                list(e.actions),
                e.rect,
                dict(e.state),
                e.accelerator,
                ref=(wid, e.name),
            )
            for e in self.trees.get(wid, [])
        ]

    def _find(self, ref):
        wid, name = ref
        return next((e for e in self.trees.get(wid, []) if e.name == name), None)

    def element_state(self, element):
        e = self._find(element.ref)
        if e is None:
            return None
        return Element(
            e.role,
            e.name,
            e.value,
            e.enabled,
            list(e.actions),
            e.rect,
            dict(e.state),
            e.accelerator,
            ref=element.ref,
        )

    def perform(self, element, action, value=None):
        e = self._find(element.ref)
        if action == 'toggle':
            e.state['toggled'] = 'on' if e.state.get('toggled') == 'off' else 'off'
        elif action == 'set_value':
            e.value = value
        eff = self.effects.get(element.ref)
        if callable(eff):
            eff()

    def focused_element(self, wid):
        target = self.focused.get(wid)
        if not target:
            return None
        for el in self.elements(wid):
            if el.name == target:
                return el
        return None

    def post_click(self, wid, x, y, button, double):
        self.posted.append(('click', wid, x, y, button, double))
        eff = self.effects.get((wid, 'post_click'))
        if callable(eff):
            eff()

    def post_text(self, wid, text):
        self.posted.append(('text', wid, text))
        doc = self.trees[wid][0]
        doc.value = (doc.value or '') + text

    def post_key(self, wid, key, mods=()):
        self.posted.append(('key', wid, key, tuple(mods)))
        eff = self.effects.get((wid, f'key:{key}'))
        if callable(eff):
            eff()

    def post_scroll(self, wid, x, y, amount, horizontal=False):
        self.posted.append(('scroll', wid, x, y, amount, horizontal))
        eff = self.effects.get((wid, 'scroll'))
        if callable(eff):
            eff()

    def fingerprint(self, wid):
        w = self.windows.get(wid)
        if w is None:
            return ''
        return fingerprint_of(w.title, self.trees.get(wid, []))

    def give_back_focus(self, wid):
        self.fg = wid
        return True

    def idle_seconds(self):
        return 10.0

    def bring_to_front(self, wid):
        self.fg = wid
        return True

    def cursor_pos(self):
        return (0, 0)

    def set_cursor_pos(self, x, y):
        pass

    def send_click(self, x, y, button, double, still_ok):
        self.screen_clicks.append((x, y, button, double))
        return still_ok()

    def send_text(self, text, still_ok):
        if not still_ok():
            return False
        # Fill the field under the last click if any.
        if self.screen_clicks:
            cx, cy = self.screen_clicks[-1][:2]
            for el in self.trees.get(self.fg, []):
                if el.rect[0] <= cx < el.rect[2] and el.rect[1] <= cy < el.rect[3]:
                    el.value = text
                    break
        return True

    def send_key(self, key, mods, still_ok):
        return still_ok()


# ── Action Pacing ────────────────────────────────────────────────────────


def test_pacing_profiles_and_normalization():
    assert (DELIBERATE.settle_poll_ms, DELIBERATE.settle_stable_ms, DELIBERATE.settle_timeout_ms) == (100, 450, 2500)
    assert DELIBERATE.max_batch_steps == 4
    assert (BALANCED.settle_poll_ms, BALANCED.settle_stable_ms, BALANCED.settle_timeout_ms) == (60, 220, 1500)
    assert BALANCED.max_batch_steps == 8
    assert (FAST.settle_poll_ms, FAST.settle_stable_ms, FAST.settle_timeout_ms) == (35, 100, 800)
    assert FAST.max_batch_steps == 12
    assert DELIBERATE.observe_max_dim >= BALANCED.observe_max_dim >= FAST.observe_max_dim > 0

    assert normalize_pacing('FAST') == 'fast'
    assert normalize_pacing('  Deliberate  ') == 'deliberate'
    assert normalize_pacing(FAST) == 'fast'
    assert normalize_pacing(None) == 'balanced'
    assert normalize_pacing('') == 'balanced'
    assert normalize_pacing('turbo') == 'balanced'


def test_current_pacing_precedence(monkeypatch):
    monkeypatch.setattr('cognitrix.computer.pacing.app_setting', lambda k, d='': 'deliberate')
    assert current_pacing() == DELIBERATE
    with use_pacing('fast'):
        assert current_pacing() == FAST
        assert current_pacing('balanced') == BALANCED
        custom = PacingProfile('custom', 10, 20, 100, 3, 512)
        assert current_pacing(custom) is custom
    assert current_pacing() == DELIBERATE

    token = turn_action_pacing.set('balanced')
    try:
        assert current_pacing() == BALANCED
    finally:
        turn_action_pacing.reset(token)


def test_computer_modules_are_sandbox_safe():
    root = pathlib.Path(__file__).resolve().parents[1] / 'cognitrix' / 'computer'
    for name in ('pacing.py', 'safety.py', 'diff.py', 'batch.py'):
        src = (root / name).read_text(encoding='utf-8')
        assert 'os.getenv' not in src, name
        assert 'os.environ' not in src, name
        assert 'cognitrix.app_settings' not in src, name


# ── Accessibility Diffs ──────────────────────────────────────────────────


def test_diff_detects_added_removed_changed_and_focus_with_new_indices():
    before = [
        Element('entry', 'Email', value='', rect=(0, 10, 200, 40)),
        Element('Button', 'Mute', actions=['toggle'], state={'toggled': 'off'}, rect=(0, 50, 100, 80)),
        Element('Text', 'Loading...', rect=(0, 90, 200, 120)),
    ]
    # Banner inserted at [0] shifts Email to [1] and Mute to [2]; Loading... removed; Submit added at [3].
    after = [
        Element('Text', 'Banner', rect=(0, 0, 200, 10)),
        Element('entry', 'Email', value='ada@example.com', rect=(0, 10, 200, 40)),
        Element('Button', 'Mute', actions=['toggle'], state={'toggled': 'on', '_page_url': 'https://x.test'}, rect=(0, 50, 100, 80)),
        Element('Button', 'Submit', actions=['invoke'], rect=(0, 90, 120, 120)),
    ]
    diff = diff_elements(before, after, focused_before=None, focused_after=after[1])
    assert diff.total_after == 4
    assert [(e.index, e.element.name) for e in diff.added] == [(0, 'Banner'), (3, 'Submit')]
    assert [e.element.name for e in diff.removed] == ['Loading...']
    assert [(c.index, c.after.name) for c in diff.changed] == [(1, 'Email'), (2, 'Mute')]
    assert any('value:' in ch for ch in diff.changed[0].changes)
    assert any('focused: False -> True' in ch for ch in diff.changed[0].changes)
    assert any("toggled: 'off' -> 'on'" in ch for ch in diff.changed[1].changes)
    assert diff.focused is not None and diff.focused.index == 1

    rendered = format_diff(diff)
    assert '+ [0] Text' in rendered and '+ [3] Button' in rendered
    assert '~ [1] entry' in rendered and '~ [2] Button' in rendered
    assert "- Text 'Loading...'" in rendered
    assert 'Focused: [1] entry' in rendered
    assert '_page_url' not in rendered and 'x.test' not in rendered


def test_diff_empty_and_truncation_and_duplicate_keys():
    same = [
        Element('CheckBox', '', state={'checked': False}, rect=(0, 0, 20, 20)),
        Element('CheckBox', '', state={'checked': False}, rect=(0, 30, 20, 50)),
    ]
    empty = diff_elements(same, list(same))
    assert not empty.has_changes
    assert format_diff(empty) == ''

    toggled = [
        Element('CheckBox', '', state={'checked': False}, rect=(0, 0, 20, 20)),
        Element('CheckBox', '', state={'checked': True}, rect=(0, 30, 20, 50)),
    ]
    dup_diff = diff_elements(same, toggled)
    assert not dup_diff.added and not dup_diff.removed
    assert len(dup_diff.changed) == 1 and dup_diff.changed[0].index == 1

    many = [Element('Button', f'Btn {i}') for i in range(10)]
    big_diff = diff_elements([], many)
    truncated = format_diff(big_diff, max_items=3)
    assert '(+7 more control changes)' in truncated


def test_action_result_text_is_backward_compatible():
    plain = ActionResult(CONFIRMED, 'Clicked Save.')
    assert plain.text() == 'confirmed: Clicked Save.'
    assert plain.diff_text == '' and plain.image_b64 is None and plain.image_mime == 'image/jpeg'

    with_diff = ActionResult(CONFIRMED, 'Clicked Save.', focus_changed=True, diff_text="+ [2] Text 'Saved'")
    assert with_diff.text() == (
        "confirmed: Clicked Save. Note: the foreground window changed during this action.\n+ [2] Text 'Saved'"
    )


# ── Change-detection settle wait ─────────────────────────────────────────


def test_change_detection_settle_waits_for_stability_and_caps_at_timeout():
    backend = ObserveFakeBackend()
    driver = Driver(backend)  # default settle_s=0.25 -> uses pacing profile
    driver.look(1)

    # Multi-stage change: updates at 20ms, again at 50ms, then stabilizes.
    def staged_update():
        def worker():
            time.sleep(0.02)
            backend.trees[1][1].name = 'Status: loading'
            time.sleep(0.03)
            backend.trees[1][1].name = 'Status: ready'

        threading.Thread(target=worker, daemon=True).start()

    backend.effects[(1, 'Open Modal')] = staged_update
    fast_custom = PacingProfile('test-fast', settle_poll_ms=15, settle_stable_ms=60, settle_timeout_ms=600, max_batch_steps=8, observe_max_dim=640)
    res = driver.act_on_element(1, 0, observe=True, pacing=fast_custom)
    assert res.status == CONFIRMED
    assert res.settled_ms is not None and 70 <= res.settled_ms < 500
    assert 'Status: ready' in res.diff_text

    # No change at all -> bounded by settle_timeout_ms.
    backend.effects.clear()
    short_timeout = PacingProfile('short', settle_poll_ms=15, settle_stable_ms=40, settle_timeout_ms=90, max_batch_steps=4, observe_max_dim=640)
    t0 = time.monotonic()
    res2 = driver.act_on_element(1, 0, observe=False, pacing=short_timeout)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert res2.status == UNVERIFIED
    assert 75 <= elapsed_ms < 350


# ── Driver act-and-observe ───────────────────────────────────────────────


def test_driver_observe_refreshes_snapshot_and_allows_chained_actions_without_look():
    backend = ObserveFakeBackend()
    driver = Driver(backend)
    driver.settle_s = 0

    _, snap0, _, _ = driver.look(1, viewer='agent-a')
    driver.look(1, viewer='agent-a')  # ensure viewer owns latest

    def open_modal():
        backend.trees[1].append(Element('Button', 'Confirm', actions=['invoke'], rect=(50, 200, 170, 240)))

    def confirm_modal():
        backend.trees[1][1].name = 'Status: confirmed'

    backend.effects[(1, 'Open Modal')] = open_modal
    backend.effects[(1, 'Confirm')] = confirm_modal

    # observe=False stays backward compatible.
    res_no_obs = driver.act_on_element(1, 2, 'toggle', viewer='agent-a')
    assert res_no_obs.diff_text == '' and res_no_obs.image_b64 is None and res_no_obs.snapshot_id is None

    # observe=True computes diff, refreshes snapshot, and attaches compact JPEG scaled to observe_max_dim.
    res1 = driver.act_on_element(1, 0, viewer='agent-a', observe=True, pacing='fast')
    assert res1.status == CONFIRMED
    assert res1.snapshot_id is not None and res1.snapshot_id != snap0.id
    assert "+ [3] Button 'Confirm'" in res1.diff_text
    assert res1.image_b64 is not None and res1.image_mime == 'image/jpeg'
    img = Image.open(io.BytesIO(base64.b64decode(res1.image_b64)))
    assert max(img.size) <= FAST.observe_max_dim
    assert res1.elements_after is not None and len(res1.elements_after) == 4

    # Next action uses the NEW control index [3] WITHOUT calling look()!
    res2 = driver.act_on_element(1, 3, viewer='agent-a', observe=True)
    assert res2.status == CONFIRMED
    assert 'Status: confirmed' in res2.diff_text

    # Another viewer's snapshot is still stale.
    with pytest.raises(Stale):
        driver.act_on_element(1, 0, viewer='agent-b')


def test_driver_observe_on_all_action_methods_and_window_close_and_hold():
    backend = ObserveFakeBackend()
    driver = Driver(backend)
    driver.settle_s = 0
    driver.look(2, viewer='v1')

    # set_text
    r_set = driver.set_text(2, 'hello', 0, viewer='v1', observe=True)
    assert r_set.status == CONFIRMED and 'hello' in r_set.diff_text and r_set.image_b64 is not None

    # type_text
    r_type = driver.type_text(2, ' world', viewer='v1', observe=True)
    assert r_type.status == CONFIRMED and 'hello world' in r_type.diff_text and r_type.image_b64 is not None

    # press_key
    backend.effects[(2, 'Save')] = lambda: setattr(backend.windows[2], 'title', 'Notes (saved)')
    r_key = driver.press_key(2, 'ctrl+s', viewer='v1', observe=True)
    assert r_key.status == CONFIRMED and r_key.snapshot_id is not None and r_key.image_b64 is not None

    # scroll
    backend.effects[(2, 'scroll')] = lambda: backend.trees[2].append(Element('Text', 'Footer'))
    r_scroll = driver.scroll(2, 'down', 2, viewer='v1', observe=True)
    assert r_scroll.status == CONFIRMED and 'Footer' in r_scroll.diff_text

    # click_point
    backend.effects[(2, 'post_click')] = lambda: backend.trees[2].append(Element('Text', 'Clicked'))
    r_click = driver.click_point(2, 400, 300, viewer='v1', observe=True)
    assert r_click.status == CONFIRMED and 'Clicked' in r_click.diff_text

    # Window closed during action does not crash observation.
    backend.effects[(2, 'Save')] = lambda: backend.windows.pop(2, None)
    r_closed = driver.press_key(2, 'ctrl+s', viewer='v1', observe=True)
    assert r_closed.diff_text == 'Window closed.' and r_closed.elements_after == []

    # Human hold skips post-action observation capture.
    backend.windows[2] = WindowInfo(2, 'Notes', 'notepad.exe', 11, rect=(0, 0, 800, 600))
    driver._held_by = 'the person'
    held_res = driver._observe_window(
        backend.windows[2], [], None, ActionResult(CONFIRMED, 'ok'), viewer='v1'
    )
    assert held_res.image_b64 is None and held_res.diff_text == '' and held_res.elements_after is None
    driver.release()


# ── Multimodal Tools + Saved Sign-In Masking ─────────────────────────────


async def test_computer_tools_return_multimodal_outcome_and_support_observe_false(monkeypatch):
    backend = ObserveFakeBackend()
    driver = Driver(backend)
    driver.settle_s = 0
    monkeypatch.setattr(tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(tools, '_saved_values', lambda: [])

    driver.look(1)
    backend.effects[(1, 'Open Modal')] = lambda: backend.trees[1].append(
        Element('Button', 'Approve', actions=['invoke'], rect=(40, 200, 140, 240))
    )
    backend.effects[(1, 'Approve')] = lambda: setattr(backend.trees[1][1], 'name', 'Status: approved')

    token, images = misc.start_image_collection()
    try:
        res1 = await tools.click_element.run(window_id=1, element=0)
        assert res1.outcome is not None and res1.outcome.status == 'success'
        assert "+ [3] Button 'Approve'" in res1.content
        assert 'Screenshot attached.' in res1.content
        assert len(images) == 1 and images[0].startswith('data:image/jpeg;base64,')

        # Immediately click the newly appeared control [3] without calling look_at_window!
        res2 = await tools.click_element.run(window_id=1, element=3)
        assert 'Status: approved' in res2.content
        assert len(images) == 2

        # observe=False skips diff and screenshot.
        res3 = await tools.click_element.run(window_id=1, element=2, action='toggle', observe=False)
        assert 'Screenshot attached' not in res3.content
        assert len(images) == 2

        # Other single-action tools also return multimodal ToolOutcome with observe=True.
        driver.look(2)
        r_set = await tools.set_text.run(window_id=2, text='hi', element=0)
        assert r_set.outcome is not None and 'hi' in r_set.content and len(images) == 3

        r_type = await tools.type_in_window.run(window_id=2, text='!')
        assert r_type.outcome is not None and 'hi!' in r_type.content and len(images) == 4

        backend.effects[(2, 'post_click')] = lambda: backend.trees[2].append(Element('Text', 'PointClicked'))
        r_pt = await tools.click_in_window.run(window_id=2, x=400, y=300)
        assert r_pt.outcome is not None and 'PointClicked' in r_pt.content and len(images) == 5

        backend.effects[(2, 'Save')] = lambda: setattr(backend.windows[2], 'title', 'Notes*')
        r_key = await tools.press_key_in_window.run(window_id=2, keys='ctrl+s')
        assert r_key.outcome is not None and 'Screenshot attached.' in r_key.content and len(images) == 6

        backend.effects[(2, 'scroll')] = lambda: backend.trees[2].append(Element('Text', 'ScrolledRow'))
        r_scr = await tools.scroll_window.run(window_id=2, direction='down', amount=2)
        assert r_scr.outcome is not None and 'ScrolledRow' in r_scr.content and len(images) == 7
    finally:
        misc.end_image_collection(token)


async def test_observed_actions_strictly_mask_saved_sign_ins_in_diff_and_screenshot(monkeypatch):
    backend = ObserveFakeBackend()
    driver = Driver(backend, sandbox=True)
    driver.settle_s = 0

    monkeypatch.setattr('cognitrix.credentials.open_secret', lambda row: dict(row.values))
    row = SimpleNamespace(
        id='GITHUB',
        name='GITHUB',
        kind='basic',
        allowed_hosts=['github.com'],
        browser_hosts=['github.com'],
        header='',
        values={'username': 'amos@example.com', 'password': 'hunter2-secret-pass'},
    )
    resolver = Resolver(owner='u1', rows={'GITHUB': row})

    async def for_owner(owner, allowed=None):
        return resolver

    async def mark_used():
        return None

    monkeypatch.setattr(Resolver, 'for_owner', staticmethod(for_owner))
    monkeypatch.setattr(resolver, 'mark_used', mark_used)
    monkeypatch.setattr(
        'cognitrix.tools.utils.current_execution_context',
        lambda: SimpleNamespace(user_id='u1', agent_id=None, session_id='s1'),
    )
    monkeypatch.setattr(tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(
        tools,
        '_saved_values',
        lambda: ['glpat-not-for-browsers', 'hunter2-secret-pass', 'amos@example.com'],
    )

    driver.look(7)
    token, images = misc.start_image_collection()
    try:
        # 1. Sign-in via set_text with observe=True: secret must not appear in text/diff, and image is masked.
        out = (await tools.set_text.run(window_id=7, text='{{secret:GITHUB.username}}', element=1)).content
        assert 'Typed the saved sign-in' in out
        assert 'amos@example.com' not in out and 'glpat' not in out and 'hunter2' not in out
        assert len(images) == 1
        img1 = Image.open(io.BytesIO(base64.b64decode(images[0].split(',', 1)[1])))
        assert img1.getpixel((250, 115)) == (128, 128, 128)  # filled Email field masked
        assert img1.getpixel((250, 215)) == (128, 128, 128)  # API key field showing saved prefix masked
        assert img1.getpixel((250, 450)) == (255, 255, 255)  # rest untouched

        # 2. Subsequent normal click_element on the same page still masks hidden fields and API key.
        backend.effects[(7, 'post_click')] = lambda: backend.trees[7].append(
            Element('Text', 'Step 2', rect=(100, 320, 240, 350))
        )
        out2 = (await tools.click_element.run(window_id=7, element=4)).content
        assert 'Step 2' in out2
        assert 'amos@example.com' not in out2 and 'glpat' not in out2
        assert len(images) == 2
        img2 = Image.open(io.BytesIO(base64.b64decode(images[1].split(',', 1)[1])))
        assert img2.getpixel((250, 115)) == (128, 128, 128)
        assert img2.getpixel((250, 215)) == (128, 128, 128)
        assert img2.getpixel((250, 450)) == (255, 255, 255)
    finally:
        misc.end_image_collection(token)


# ── Audit Regressions: H6 (RemoteDriver geometry), M10 (observe errors), L7 (diff O(N)) ──


def test_remote_driver_sync_observed_snapshot_geometry_and_pacing_setting(monkeypatch):
    from cognitrix import app_settings
    from cognitrix.computer.sandbox import result_from_dict, result_to_dict
    from cognitrix.computer.sandbox.client import RemoteDriver
    from cognitrix.computer.sandbox.worker import Worker

    # 1. Wire round-trip preserves authoritative snapshot geometry fields.
    wire = result_to_dict(
        ActionResult(
            CONFIRMED,
            'ok',
            snapshot_id='s42',
            elements_after=[Element('Button', 'Go')],
            snapshot_origin=(120, 80),
            snapshot_size=(1600, 900),
            snapshot_scale=2.5,
        )
    )
    decoded = result_from_dict(wire)
    assert decoded.snapshot_origin == (120, 80)
    assert decoded.snapshot_size == (1600, 900)
    assert decoded.snapshot_scale == pytest.approx(2.5)

    # 2. RemoteDriver forwards engine COGNITRIX_ACTION_PACING and adopts moved/resized geometry,
    # even when no prior look() ran (old is None).
    backend = ObserveFakeBackend()
    sandboxed = Driver(backend, sandbox=True)
    sandboxed.settle_s = 0
    worker = Worker(sandboxed)
    seen_calls: list[tuple[str, dict]] = []

    class Box:
        def request(self, method, path, body=None, timeout=None):
            seen_calls.append((body['method'], dict(body.get('args') or {})))
            return worker.call(body['method'], body.get('args') or {}, body.get('actor'))

        def desktop(self, name):
            return {'name': name}

    remote = RemoteDriver(Box(), 'agent-geom')
    app_settings.override('COGNITRIX_ACTION_PACING', 'fast')
    try:
        assert RemoteDriver._pacing_name(None) == 'fast'
        # No prior look() on window 2 -> old is None; observed press_key must populate _snapshots[2].
        backend.windows[2].rect = (100, 50, 1380, 850)  # 1280x800 at (100, 50)
        res_first = remote.press_key(2, 'ctrl+s', viewer='v1', observe=True)
        assert seen_calls[-1][1]['pacing'] == 'fast'
        assert res_first.snapshot_origin == (100, 50)
        assert res_first.snapshot_size == (1280, 800)
        assert res_first.snapshot_scale == pytest.approx(2.0)  # 1280 / FAST.observe_max_dim(640)
        assert 2 in remote._snapshots
        snap = remote._snapshots[2]
        assert snap.origin == (100, 50) and snap.size == (1280, 800) and snap.scale == pytest.approx(2.0)

        # Window moves and resizes during next observed action -> client snapshot tracks worker exactly.
        def move_and_resize():
            backend.windows[2].rect = (250, 120, 1050, 720)  # 800x600 at (250, 120)

        backend.effects[(2, 'Save')] = move_and_resize
        res_second = remote.act_on_element(2, 1, viewer='v1', observe=True)
        worker_snap = sandboxed._snapshots[2]
        client_snap = remote._snapshots[2]
        assert res_second.snapshot_origin == (250, 120)
        assert client_snap.origin == worker_snap.origin == (250, 120)
        assert client_snap.size == worker_snap.size == (800, 600)
        assert client_snap.scale == pytest.approx(worker_snap.scale)
    finally:
        app_settings.override('COGNITRIX_ACTION_PACING', None)

    # 3. Older worker omitting geometry fields still populates snapshot when old is None via backend.window().
    class OldWorkerBox:
        def request(self, method, path, body=None, timeout=None):
            m = body['method']
            if m == 'window':
                return {'ok': True, 'result': {'id': 9, 'title': 'Old', 'app': 'old', 'pid': 1,
                                               'rect': [10, 20, 810, 620]}}
            return {
                'ok': True,
                'result': {
                    'status': CONFIRMED,
                    'message': 'ok',
                    'focus_changed': False,
                    'snapshot_id': 's99',
                    'elements_after': [{'role': 'Button', 'name': 'OK', 'rect': [20, 30, 80, 60]}],
                },
            }

    old_remote = RemoteDriver(OldWorkerBox(), 'agent-old')
    old_remote.press_key(9, 'enter', viewer='v1', observe=True, pacing='balanced')
    assert 9 in old_remote._snapshots
    assert old_remote._snapshots[9].origin == (10, 20)
    assert old_remote._snapshots[9].size == (800, 600)


def test_driver_observe_exceptions_return_already_succeeded_result(monkeypatch):
    backend = ObserveFakeBackend()
    driver = Driver(backend)
    driver.settle_s = 0
    driver.look(2)

    # 1. Post-action backend.elements() raises COM/AT-SPI error -> action still succeeds cleanly.
    orig_elements = backend.elements
    calls = {'n': 0}

    def flaky_elements(wid):
        calls['n'] += 1
        raise RuntimeError('AT-SPI peer vanished')

    monkeypatch.setattr(backend, 'elements', flaky_elements)
    res = driver.set_text(2, 'persisted', 0, observe=True)
    assert res.status == CONFIRMED
    assert backend.trees[2][0].value == 'persisted'
    assert calls['n'] >= 1

    # 2. Pre-action backend.elements() raises when no snapshot cached -> action still executes.
    driver._snapshots.pop(2, None)
    res2 = driver.press_key(2, 'enter', observe=True)
    assert res2.status in (CONFIRMED, UNVERIFIED)

    # 3. Post-action backend.window() raises inside _observe_window -> returns original result.
    monkeypatch.setattr(backend, 'elements', orig_elements)
    driver.look(2)
    orig_window = backend.window
    window_calls = {'n': 0}

    def flaky_window(wid):
        window_calls['n'] += 1
        if window_calls['n'] >= 2:
            raise OSError('X11 BadWindow')
        return orig_window(wid)

    monkeypatch.setattr(backend, 'window', flaky_window)
    res3 = driver.set_text(2, 'still-ok', 0, observe=True)
    assert res3.status == CONFIRMED
    assert backend.trees[2][0].value == 'still-ok'


def test_diff_pair_bucket_scales_linearly_on_dense_duplicate_controls():
    before = [
        Element('Text', '', value=f'row-{i % 5}', rect=(0, i * 20, 200, (i + 1) * 20))
        for i in range(300)
    ]
    after = [
        Element('Text', '', value=f'row-{i % 5}', rect=(0, i * 20, 200, (i + 1) * 20))
        for i in range(300)
    ]
    after[150] = Element('Text', '', value='row-edited', rect=(0, 150 * 20, 200, 151 * 20))

    t0 = time.perf_counter()
    diff = diff_elements(before, after)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert not diff.added and not diff.removed
    assert len(diff.changed) == 1 and diff.changed[0].index == 150
    assert elapsed_ms < 250.0
