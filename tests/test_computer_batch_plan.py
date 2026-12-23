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


# ── Audit Regressions: H1, H3/M12a, H4, H6, M11, M13, L6 ────────────────


async def test_run_action_plan_rejects_linked_browser_and_paired_pc(monkeypatch):
    called = []
    monkeypatch.setattr(tools, '_driver', lambda actor, computer='agent': called.append(computer))

    # Explicit computer='browser' fails clearly without touching any driver.
    r_browser_arg = await tools.run_action_plan.run(
        window_id=1,
        steps=[{'action': 'scroll', 'direction': 'down'}],
        computer='browser',
    )
    assert r_browser_arg.outcome is not None and r_browser_arg.outcome.status == 'error'
    assert r_browser_arg.outcome.error is not None and r_browser_arg.outcome.error.code == 'unsupported'
    assert 'linked browser' in r_browser_arg.content.lower()

    # Active linked browser context fails clearly.
    set_execution_context(ToolExecutionContext(user_id='u1', browser='br-1'))
    try:
        r_browser_ctx = await tools.run_action_plan.run(
            window_id=1,
            steps=[{'action': 'scroll', 'direction': 'down'}],
        )
    finally:
        set_execution_context(ToolExecutionContext())
    assert r_browser_ctx.outcome is not None and r_browser_ctx.outcome.error.code == 'unsupported'
    assert 'linked browser' in r_browser_ctx.content.lower()

    # Active paired PC context routes to run_remote (and reports unsupported on older paired PCs).
    from cognitrix.computer.paired import turn as paired_turn

    remote_calls = []

    async def fake_run_remote_ok(tool_obj, args):
        remote_calls.append((tool_obj.name, args))
        return 'Completed 1/1 steps.'

    monkeypatch.setattr(paired_turn, 'run_remote', fake_run_remote_ok)
    set_execution_context(ToolExecutionContext(user_id='u1', device='pc-1'))
    try:
        r_pc_ok = await tools.run_action_plan.run(
            window_id=1,
            steps=[{'action': 'scroll', 'direction': 'down'}],
        )
    finally:
        set_execution_context(ToolExecutionContext())
    assert r_pc_ok.outcome is not None and r_pc_ok.outcome.status == 'success'
    assert len(remote_calls) == 1 and remote_calls[0][0] == 'Run Action Plan'

    async def fake_run_remote_old(tool_obj, args):
        return "Error: Run Action Plan doesn't run on a paired PC."

    monkeypatch.setattr(paired_turn, 'run_remote', fake_run_remote_old)
    set_execution_context(ToolExecutionContext(user_id='u1', device='pc-1'))
    try:
        r_pc_old = await tools.run_action_plan.run(
            window_id=1,
            steps=[{'action': 'scroll', 'direction': 'down'}],
        )
    finally:
        set_execution_context(ToolExecutionContext())
    assert r_pc_old.outcome is not None and r_pc_old.outcome.error.code == 'unsupported'
    assert 'paired pc' in r_pc_old.content.lower()
    assert called == []


def test_remote_driver_elements_rpc_batch_plan_no_png_no_scale_drift_and_held_by():
    from cognitrix.computer.sandbox.client import RemoteDriver
    from cognitrix.computer.sandbox.worker import Worker

    backend = BatchFakeBackend()
    backend.windows[1].rect = (0, 0, 1280, 800)
    sandboxed = Driver(backend, sandbox=True)
    sandboxed.settle_s = 0
    worker = Worker(sandboxed)
    rpc_methods: list[str] = []

    class RecordingBox:
        def request(self, method, path, body=None, timeout=None):
            rpc_methods.append(body['method'])
            return worker.call(body['method'], body.get('args') or {}, body.get('actor'))

        def desktop(self, name):
            return {'name': name}

    remote = RemoteDriver(RecordingBox(), 'agent-batch')
    remote.look(1, viewer='v1')
    rpc_methods.clear()

    def spawn_button():
        def later():
            time.sleep(0.02)
            backend.trees[1].append(Element('Button', 'Continue', actions=['invoke'], rect=(20, 200, 140, 240)))

        threading.Thread(target=later, daemon=True).start()

    backend.effects[(1, 'Go')] = spawn_button
    clicked_continue = []
    backend.effects[(1, 'Continue')] = lambda: clicked_continue.append(True)

    res = execute_action_plan(
        remote,
        1,
        [
            {'action': 'click', 'name': 'Go'},
            {'action': 'wait_for', 'name': 'Continue', 'timeout_ms': 600},
            {'action': 'click', 'name': 'Continue'},
        ],
        pacing='fast',
        viewer='v1',
    )
    assert res.ok is True
    assert clicked_continue == [True]
    # Intermediate reads & wait_for polling used lightweight 'elements' RPC (no PNGs); only _final_observe called 'look'.
    assert rpc_methods.count('elements') >= 3
    assert rpc_methods.count('look') == 1
    # _final_observe did NOT rescale or desync engine snapshot scale from worker snapshot scale.
    assert remote._snapshots[1].scale == sandboxed._snapshots[1].scale == 1.0
    assert res.image_b64 is not None
    obs_img = Image.open(io.BytesIO(base64.b64decode(res.image_b64)))
    assert obs_img.size == (1280, 800)

    # Worker hold -> RemoteDriver.held_by reports holder and halts batch plan before executing.
    sandboxed.hold('Amos')
    try:
        assert remote.held_by == 'Amos'
        stopped = execute_action_plan(remote, 1, [{'action': 'scroll', 'direction': 'down'}], viewer='v1')
        assert stopped.ok is False
        assert stopped.outcomes[0].status == 'stopped'
        assert 'Amos' in (stopped.stopped_reason or '')
    finally:
        sandboxed.release()
    assert remote.held_by is None

    # Older sandbox worker without 'elements' RPC degrades cleanly to look() fallback.
    class LegacyElementsBox:
        def request(self, method, path, body=None, timeout=None):
            if body['method'] == 'elements':
                return {'ok': False, 'error': 'bad_method', 'message': "unknown method 'elements'"}
            return worker.call(body['method'], body.get('args') or {}, body.get('actor'))

    legacy_remote = RemoteDriver(LegacyElementsBox(), 'agent-legacy')
    legacy_remote.look(1, viewer='v1')
    state = legacy_remote.elements(1, viewer='v1', refresh=True)
    assert state['window'] is not None and len(state['elements']) >= 4


async def test_run_action_plan_blocks_secret_substring_oracle_and_redacts_output(monkeypatch):
    driver, backend = _driver()
    secret = 'glpat-not-for-browsers'
    monkeypatch.setattr(tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(tools, '_saved_values', lambda: [secret])
    driver.look(7)

    # 1. value_contains oracle on hidden field MUST fail and never quote the raw secret.
    probe = await tools.run_action_plan.run(
        window_id=7,
        steps=[
            {
                'action': 'set_text',
                'element': 1,
                'text': 'ok',
                'expect': {'value_contains': {'element': 0, 'text': 'glpat'}},
            }
        ],
    )
    assert probe.outcome is not None and probe.outcome.status == 'error'
    assert 'glpat-not-for' not in probe.content
    assert '[saved sign-in hidden]' in probe.content

    # 2. wait_for(text=...) cannot probe hidden secret values either (times out instead of matching).
    wait_probe = await tools.run_action_plan.run(
        window_id=7,
        steps=[{'action': 'wait_for', 'text': 'glpat-not', 'timeout_ms': 30}],
    )
    assert wait_probe.outcome is not None and wait_probe.outcome.status == 'error'
    assert 'Timed out' in wait_probe.content

    # 3. Any secret echoed into window title / head / assertion_error is redacted in final formatted output.
    backend.windows[7].title = f'Token={secret}'
    title_fail = await tools.run_action_plan.run(
        window_id=7,
        steps=[
            {
                'action': 'set_text',
                'element': 1,
                'text': 'ok2',
                'expect': {'title_contains': 'OtherTitle'},
            }
        ],
    )
    assert title_fail.outcome is not None and title_fail.outcome.status == 'error'
    assert secret not in title_fail.content
    assert '[saved sign-in hidden]' in title_fail.content


async def test_run_action_plan_lazy_normalized_coords_and_move_resize_refresh(monkeypatch):
    driver, backend = _driver()
    monkeypatch.setattr(tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(tools, '_saved_values', lambda: [])
    driver.look(1)  # initial rect (0, 0, 1000, 700), scale 1.0

    # Step 1 resizes and moves the window; Step 2 clicks normalized (500, 500) -> center of NEW rect!
    def resize_and_move():
        backend.windows[1].rect = (200, 100, 1800, 900)  # origin=(200, 100), size=(1600, 800)
        # Keep controls outside center (1000, 500) so post_click receives the raw screen point.
        backend.trees[1][1].rect = (220, 120, 300, 150)

    backend.effects[(1, 'Go')] = resize_and_move

    tok = misc.coords_normalized.set(True)
    try:
        res = await tools.run_action_plan.run(
            window_id=1,
            steps=[
                {'action': 'click', 'name': 'Go'},
                {'action': 'click', 'x': 500, 'y': 500},
            ],
        )
    finally:
        misc.coords_normalized.reset(tok)

    assert res.outcome is not None and res.outcome.status == 'success', res.content
    clicks = [p for p in backend.posted if p[0] == 'click']
    assert len(clicks) == 1
    # Center of (200..1800, 100..900) is (1000, 500) — NOT stale (500, 350) and NOT double-offset!
    assert (clicks[0][2], clicks[0][3]) == (1000, 500)


def test_batch_refresh_snapshot_updates_origin_size_no_double_offset_on_element_click():
    driver, backend = _driver()
    driver.look(1)  # rect (0, 0, 1000, 700)

    def move_window():
        backend.windows[1].rect = (300, 200, 1300, 900)
        for el in backend.trees[1]:
            r = el.rect
            el.rect = (r[0] + 300, r[1] + 200, r[2] + 300, r[3] + 200)
        # Force chromium-like pixel click on element [1] to observe exact screen coords.
        backend.windows[1].kind = 'chromium'

    backend.effects[(1, 'Search')] = move_window
    res = execute_action_plan(
        driver,
        1,
        [
            {'action': 'set_text', 'element': 0, 'text': 'moved'},
            {'action': 'click', 'element': 1},
        ],
    )
    assert res.ok is True
    # Element [1] moved from (320, 20, 400, 50) to (620, 220, 700, 250) -> center (660, 235), NOT (960, 435).
    clicks = [p for p in backend.posted if p[0] == 'click']
    assert len(clicks) == 1
    assert (clicks[0][2], clicks[0][3]) == (660, 235)


def test_timing_excludes_local_only_tools_from_pc_and_browser_and_evidence_tracks_them():
    from cognitrix.tasks import evidence

    for name in ('Show On Screen', 'Do In Window'):
        assert name not in timing._PC_TOOLS
        assert name not in timing._BROWSER_TOOLS
        assert timing.which(name, {}, SimpleNamespace(browser='br-1', device=None)) == timing.SANDBOX
        assert timing.which(name, {'computer': 'person'}, SimpleNamespace(browser='br-1', device=None)) == timing.LOCAL
        assert timing.which(name, {}, SimpleNamespace(browser=None, device='pc-1')) == timing.SANDBOX

    assert 'Run Action Plan' in timing._PC_TOOLS
    assert timing.which('Run Action Plan', {}, SimpleNamespace(browser=None, device='pc-1')) == timing.PAIRED_PC
    assert timing.which('Click Element', {}, SimpleNamespace(browser='br-1', device=None)) == timing.BROWSER
    assert timing.which('Click Element', {}, SimpleNamespace(browser=None, device='pc-1')) == timing.PAIRED_PC

    assert evidence.is_screen_action('run_action_plan')
    assert evidence.is_screen_action('Run Action Plan')
    assert evidence.is_screen_action('do_in_window')
    assert evidence.is_screen_action('Do In Window')


def test_focused_matches_prefers_ref_and_invalid_step_types_handled():
    from cognitrix.computer.batch import check_expect

    els = [
        Element('entry', 'Field', value='a', rect=(0, 0, 100, 30), ref='ref-0'),
        Element('entry', 'Field', value='b', rect=(0, 40, 100, 70), ref='ref-1'),
    ]
    assert check_expect({'focused': 1}, els, els[1], None) is None
    assert check_expect({'focused': 0}, els, els[1], None) is not None

    # Non-numeric dict in x / timeout_ms raises TypeError inside StepSpec.from_dict -> caught cleanly.
    driver, _ = _driver()
    driver.look(1)
    bad = execute_action_plan(driver, 1, [{'action': 'click', 'x': {}, 'y': 10}])
    assert bad.ok is False and 'Step 1 invalid:' in (bad.stopped_reason or '')

    # String 'false' for use_screen / double parses as False, not bool('false') == True.
    spec = StepSpec.from_dict({'action': 'click', 'element': 0, 'use_screen': 'false', 'double': 'false'})
    assert spec.use_screen is False and spec.double is False


def test_batch_snapshot_refresh_preserves_crop_geometry():
    driver, backend = _driver()
    backend.windows[1] = WindowInfo(1, 'App', 'app.exe', 10, rect=(0, 0, 800, 600))
    backend.capture = lambda wid: (Image.new('RGB', (800, 600)), (0, 0), '')
    clicks = []
    backend.post_click = lambda wid, x, y, btn='left', dbl=False, **kw: clicks.append((x, y))

    driver.look(1, crop=(100, 50, 200, 120))
    res = execute_action_plan(driver, 1, [
        {'action': 'click', 'x': 40, 'y': 30},
        {'action': 'click', 'x': 40, 'y': 30},
    ])
    assert res.ok is True
    assert clicks == [(140, 80), (140, 80)]


def test_batch_aborted_drag_releases_at_moved_position_and_honors_held_mods():
    driver, backend = _driver()
    events = []
    backend.post_mouse_button = lambda wid, action, x, y, btn='left': events.append(('btn', action, x, y, btn))
    backend.post_move = lambda wid, x, y: events.append(('move', x, y))
    backend.post_click = lambda wid, x, y, btn='left', dbl=False, **kw: events.append(('click', x, y))
    backend.post_key_state = lambda wid, key, action: events.append(('key_state', key, action))
    backend.perform = lambda el, action, value=None: events.append(('perform', el.name, action))

    driver.look(1)
    # 1) mouse_down -> move -> failing step releases at moved (300, 300), not (100, 100)
    res = execute_action_plan(driver, 1, [
        {'action': 'mouse_down', 'x': 100, 'y': 100},
        {'action': 'move', 'x': 300, 'y': 300},
        {'action': 'click', 'element': 999},  # missing element -> fails and triggers cleanup
    ])
    assert res.ok is False
    assert ('btn', 'down', 100, 100, 'left') in events
    assert ('move', 300, 300) in events
    assert ('btn', 'up', 300, 300, 'left') in events
    assert ('btn', 'up', 100, 100, 'left') not in events

    # 2) Held modifier + default numbered element click in batch routes via click_point, not perform
    events.clear()
    res2 = execute_action_plan(driver, 1, [
        {'action': 'key_down', 'keys': 'ctrl'},
        {'action': 'click', 'element': 1},  # Button 'Go' at (320, 20, 400, 50) -> center (360, 35)
        {'action': 'key_up', 'keys': 'ctrl'},
    ])
    assert res2.ok is True
    assert ('click', 360, 35) in events
    assert not any(e[0] == 'perform' for e in events)
