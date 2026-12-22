"""Tests for batched action plans (cognitrix/computer/batch.py),
run_action_plan tool, saved-sign-in guard/masking, and timing tool registration."""
from __future__ import annotations

import base64
import io
import threading
import time
from types import SimpleNamespace

from PIL import Image

from cognitrix.computer import (
    CONFIRMED,
    FAILED,
    Driver,
    Element,
    WindowInfo,
    fingerprint_of,
    timing,
)
from cognitrix.computer.batch import (
    BatchPlanResult,
    StepSpec,
    execute_action_plan,
)
from cognitrix.computer.pacing import BALANCED, DELIBERATE, FAST, PacingProfile
from cognitrix.tools import computer as tools
from cognitrix.tools import misc
from cognitrix.tools.resilient_tool_wrapper import ResilientToolManager
from cognitrix.tools.utils import ToolExecutionContext, set_execution_context


class BatchFakeBackend:
    """Controllable fake backend for multi-step batch action plans."""

    def __init__(self):
        self.windows = {
            1: WindowInfo(1, 'Form App', 'form.exe', 10, rect=(0, 0, 1000, 700)),
            7: WindowInfo(7, 'Settings', 'chromium', 11, rect=(0, 0, 800, 600), kind='chromium'),
        }
        self.trees = {
            1: [
                Element('entry', 'Search', value='', actions=['set_value'], rect=(20, 20, 300, 50)),
                Element('Button', 'Go', actions=['invoke'], rect=(320, 20, 400, 50)),
                Element('Text', 'Loading', rect=(20, 70, 200, 100)),
                Element('Button', 'Delete All', actions=['invoke'], rect=(420, 20, 520, 50)),
            ],
            7: [
                Element(
                    'entry',
                    'API key',
                    value='glpat-not-for-browsers-abcdef'[:20],
                    rect=(100, 100, 400, 130),
                ),
                Element('entry', 'Nickname', value='', actions=['set_value'], rect=(100, 160, 400, 190)),
                Element('Button', 'Save', actions=['invoke'], rect=(100, 220, 200, 260)),
            ],
        }
        self.focused: dict[int, str | None] = {1: 'Search', 7: 'Nickname'}
        self.fg = 99
        self.effects: dict[tuple[int, str], object] = {}
        self.posted: list[tuple] = []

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
        return Image.new('RGB', (w.rect[2] - w.rect[0], w.rect[3] - w.rect[1]), (255, 255, 255)), w.rect[:2], ''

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
        if action == 'set_value':
            e.value = value
            self.focused[element.ref[0]] = e.name
        eff = self.effects.get(element.ref)
        if callable(eff):
            eff()

    def focused_element(self, wid):
        name = self.focused.get(wid)
        if not name:
            return None
        return next((e for e in self.elements(wid) if e.name == name), None)

    def post_click(self, wid, x, y, button, double):
        self.posted.append(('click', wid, x, y, button, double))
        eff = self.effects.get((wid, 'post_click'))
        if callable(eff):
            eff()

    def post_text(self, wid, text):
        self.posted.append(('text', wid, text))
        target = self.focused.get(wid)
        for e in self.trees[wid]:
            if e.name == target:
                e.value = (e.value or '') + text
                break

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
        return still_ok()

    def send_text(self, text, still_ok):
        return still_ok()

    def send_key(self, key, mods, still_ok):
        return still_ok()


def _driver(backend: BatchFakeBackend | None = None):
    b = backend or BatchFakeBackend()
    d = Driver(b)
    d.settle_s = 0
    return d, b


def test_batch_plan_executes_all_actions_and_assertions_and_refreshes_snapshot():
    driver, backend = _driver()
    driver.look(1, viewer='agent-1')

    def on_go():
        # Remove Loading, update title, and spawn async results element.
        backend.trees[1] = [e for e in backend.trees[1] if e.name != 'Loading']
        backend.windows[1].title = 'Form App - Results'

        def delayed():
            time.sleep(0.03)
            backend.trees[1].append(Element('Text', 'Result #1: Match', rect=(20, 120, 300, 150)))

        threading.Thread(target=delayed, daemon=True).start()

    backend.effects[(1, 'Go')] = on_go
    backend.effects[(1, 'key:enter')] = lambda: backend.trees[1].append(
        Element('Button', 'Open Item', actions=['invoke'], rect=(20, 170, 140, 200))
    )
    backend.effects[(1, 'scroll')] = lambda: backend.trees[1].append(
        Element('Text', 'End of list', rect=(20, 600, 200, 630))
    )

    steps = [
        {
            'action': 'set_text',
            'element': 0,
            'text': 'skydive',
            'expect': {'value_contains': {'element': 0, 'text': 'skydive'}, 'focused': 'Search'},
        },
        {
            'action': 'type',
            'text': ' plan',
            'expect': {'value_contains': 'skydive plan'},
        },
        {
            'action': 'click',
            'name': 'Go',
            'role': 'Button',
            'expect': {'not_exists': 'Loading', 'title_contains': 'Results'},
        },
        {
            'action': 'wait_for',
            'text': 'Result #1',
            'timeout_ms': 1000,
        },
        {
            'action': 'press_key',
            'keys': 'enter',
            'expect': {'exists': {'role': 'Button', 'name': 'Open Item'}},
        },
        {
            'action': 'scroll',
            'direction': 'down',
            'amount': 2,
            'expect': {'exists': 'End of list'},
        },
    ]

    result = execute_action_plan(driver, 1, steps, viewer='agent-1')
    assert isinstance(result, BatchPlanResult)
    assert result.ok is True
    assert result.steps_completed == 6 and result.steps_total == 6
    assert result.stopped_reason is None
    assert all(o.ok for o in result.outcomes)
    assert result.snapshot_id is not None
    assert result.image_b64 is not None and result.image_mime == 'image/jpeg'
    assert 'Open Item' in result.diff_text and 'End of list' in result.diff_text
    assert 'Action plan completed (6/6 steps' in result.trace_text()

    # Refreshed snapshot lets the same viewer immediately act on the newly appeared button without look().
    open_idx = next(i for i, e in enumerate(result.elements_after) if e.name == 'Open Item')
    follow_up = driver.act_on_element(1, open_idx, viewer='agent-1')
    assert follow_up.status in (CONFIRMED, 'unverified')


def test_batch_plan_stops_immediately_on_assertion_mismatch():
    driver, backend = _driver()
    driver.look(1)
    ran_second = []
    backend.effects[(1, 'Go')] = lambda: ran_second.append(True)

    steps = [
        {'action': 'set_text', 'element': 0, 'text': 'abc', 'expect': {'title_contains': 'Does Not Exist'}},
        {'action': 'click', 'element': 1},
    ]
    res = execute_action_plan(driver, 1, steps)
    assert res.ok is False
    assert res.steps_completed == 0
    assert len(res.outcomes) == 1
    assert res.outcomes[0].status == 'assertion_failed'
    assert res.outcomes[0].assertion_ok is False
    assert 'Does Not Exist' in (res.outcomes[0].assertion_error or '')
    assert ran_second == []  # stopped before step 2
    assert res.image_b64 is not None  # still captures screenshot where it stopped


def test_batch_plan_enforces_pacing_max_batch_steps():
    driver, _ = _driver()
    driver.look(1)

    five_steps = [{'action': 'scroll', 'direction': 'down'} for _ in range(DELIBERATE.max_batch_steps + 1)]
    res_delib = execute_action_plan(driver, 1, five_steps, pacing='deliberate')
    assert res_delib.ok is False
    assert res_delib.steps_completed == 0
    assert 'exceeding the deliberate pacing limit of 4' in (res_delib.stopped_reason or '')

    nine_steps = [{'action': 'scroll', 'direction': 'down'} for _ in range(BALANCED.max_batch_steps + 1)]
    res_bal = execute_action_plan(driver, 1, nine_steps, pacing='balanced')
    assert res_bal.ok is False and 'limit of 8' in (res_bal.stopped_reason or '')

    thirteen_steps = [{'action': 'scroll', 'direction': 'down'} for _ in range(FAST.max_batch_steps + 1)]
    res_fast = execute_action_plan(driver, 1, thirteen_steps, pacing='fast')
    assert res_fast.ok is False and 'limit of 12' in (res_fast.stopped_reason or '')

    # Within deliberate limit (4 steps) succeeds.
    fast_4 = PacingProfile('deliberate', 10, 10, 100, 4, 640)
    res_ok = execute_action_plan(driver, 1, five_steps[:4], pacing=fast_4)
    assert res_ok.ok is True and res_ok.steps_completed == 4


def test_batch_plan_honors_stop_check_and_safety_check():
    driver, backend = _driver()
    driver.look(1)
    delete_clicked = []
    backend.effects[(1, 'Delete All')] = lambda: delete_clicked.append(True)

    # safety_check blocks step 2 before execution.
    def safety(step: StepSpec):
        if step.action == 'click' and (step.name == 'Delete All' or step.element == 3):
            return 'Refused: destructive Delete All button'
        return None

    res = execute_action_plan(
        driver,
        1,
        [
            {'action': 'set_text', 'element': 0, 'text': 'hello'},
            {'action': 'click', 'name': 'Delete All'},
        ],
        safety_check=safety,
    )
    assert res.ok is False
    assert res.steps_completed == 1
    assert res.outcomes[-1].status == 'blocked'
    assert 'Delete All' in (res.stopped_reason or '')
    assert delete_clicked == []

    # stop_check halts before step 2.
    calls = 0

    def stop_on_second():
        nonlocal calls
        calls += 1
        return 'User pressed Stop' if calls >= 2 else False

    res_stop = execute_action_plan(
        driver,
        1,
        [
            {'action': 'set_text', 'element': 0, 'text': 'step1'},
            {'action': 'click', 'element': 1},
        ],
        stop_check=stop_on_second,
    )
    assert res_stop.ok is False
    assert res_stop.steps_completed == 1
    assert res_stop.outcomes[-1].status == 'stopped'
    assert 'User pressed Stop' in (res_stop.stopped_reason or '')


def test_batch_plan_wait_for_title_and_timeout():
    driver, backend = _driver()
    driver.look(1)

    def rename_later():
        time.sleep(0.02)
        backend.windows[1].title = 'Dashboard Ready'

    threading.Thread(target=rename_later, daemon=True).start()
    res = execute_action_plan(driver, 1, [{'action': 'wait_for', 'title': 'Dashboard Ready', 'timeout_ms': 500}])
    assert res.ok is True and res.steps_completed == 1

    res_timeout = execute_action_plan(
        driver,
        1,
        [{'action': 'wait_for', 'element': 'NeverAppears', 'timeout_ms': 40}],
    )
    assert res_timeout.ok is False
    assert res_timeout.outcomes[0].status == FAILED
    assert 'Timed out' in res_timeout.outcomes[0].message


async def test_run_action_plan_tool_masks_secrets_and_rejects_secret_placeholders(monkeypatch):
    driver, backend = _driver()
    monkeypatch.setattr(tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(tools, '_saved_values', lambda: ['glpat-not-for-browsers'])
    driver.look(7)

    # Secret placeholders are refused before running any step.
    refused = await tools.run_action_plan.run(
        window_id=7,
        steps=[{'action': 'set_text', 'element': 1, 'text': '{{secret:GITHUB.password}}'}],
    )
    assert refused.outcome is not None and refused.outcome.status == 'error'
    assert 'cannot be used in run_action_plan' in refused.content
    assert backend.trees[7][1].value == ''

    # Normal plan runs, masks the visible API key field in both diff and screenshot.
    backend.effects[(7, 'post_click')] = lambda: backend.trees[7].append(
        Element('Text', 'Saved!', rect=(100, 300, 200, 330))
    )
    token, images = misc.start_image_collection()
    try:
        res = await tools.run_action_plan.run(
            window_id=7,
            steps=[
                {'action': 'set_text', 'element': 1, 'text': 'Amos', 'expect': {'value_contains': 'Amos'}},
                {'action': 'click', 'element': 2, 'expect': {'exists': 'Saved!'}},
            ],
            pacing='fast',
        )
    finally:
        misc.end_image_collection(token)

    assert res.outcome is not None and res.outcome.status == 'success'
    assert 'Action plan completed (2/2 steps' in res.content
    assert 'Saved!' in res.content
    assert 'glpat' not in res.content
    assert len(images) == 1
    img = Image.open(io.BytesIO(base64.b64decode(images[0].split(',', 1)[1])))
    # API key rect (100, 100, 400, 130) scaled by fast observe_max_dim=640 (800 -> 640, scale=1.25): center ~(200, 92).
    snap = driver._snapshots[7]
    cx = round((250 - snap.origin[0]) / snap.scale)
    cy = round((115 - snap.origin[1]) / snap.scale)
    assert img.getpixel((cx, cy)) == (128, 128, 128)
    assert img.getpixel((cx, round(450 / snap.scale))) == (255, 255, 255)


async def test_timing_includes_new_skydive_computer_tools(monkeypatch):
    for canonical, snake in (
        ('Run Action Plan', 'run_action_plan'),
        ('Show On Screen', 'show_on_screen'),
        ('Do In Window', 'do_in_window'),
    ):
        assert canonical in timing.COMPUTER_TOOLS
        assert timing.tool_name(canonical) == canonical
        assert timing.tool_name(snake) == canonical

    driver, _ = _driver()
    driver.look(1)
    monkeypatch.setattr(tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(tools, '_saved_values', lambda: [])
    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-batch', agent_id='a-batch'))
    token = timing.start_turn()
    try:
        got = await ResilientToolManager().run_tool(
            tools.run_action_plan,
            {'window_id': 1, 'steps': [{'action': 'set_text', 'element': 0, 'text': 'timed'}]},
            max_retries=1,
            attempt_recovery=False,
        )
        assert got.success
        summary = timing.turn_summary()
    finally:
        timing.end_turn(token)
        set_execution_context(ToolExecutionContext())

    assert summary is not None and summary['actions'] == 1 and summary['looks'] == 0
