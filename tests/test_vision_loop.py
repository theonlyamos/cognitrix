"""Tests for the two-tier "brain + fast hands" vision loop
(cognitrix/computer/vision_loop.py) and the do_in_window tool
(cognitrix/tools/vision_loop.py)."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from cognitrix import app_settings
from cognitrix.computer import (
    Driver,
    Element,
    WindowInfo,
    fingerprint_of,
    overlay,
    timing,
)
from cognitrix.computer.pacing import FAST
from cognitrix.computer.screen_stream import ScreenStreamMonitor
from cognitrix.computer.vision_loop import (
    NO_PROGRESS_REASON,
    FastHandsConfig,
    FastHandsRunner,
    VisionAction,
    VisionLoopResult,
    fast_hands_enabled,
    parse_vision_action,
    resolve_fast_hands_llm,
)
from cognitrix.providers.base import LLM
from cognitrix.tools import computer as computer_tools
from cognitrix.tools import misc
from cognitrix.tools.resilient_tool_wrapper import ResilientToolManager
from cognitrix.tools.utils import ToolExecutionContext, set_execution_context
from cognitrix.tools.vision_loop import do_in_window
from cognitrix.utils.llm_response import LLMResponse


class VisionFakeBackend:
    """Controllable fake desktop backend for fast-hands vision loop tests."""

    def __init__(self) -> None:
        self.windows: dict[int, WindowInfo] = {
            1: WindowInfo(1, 'Tasks App', 'tasks.exe', 101, rect=(0, 0, 800, 600)),
            2: WindowInfo(2, 'Compose - Gmail', 'chromium', 102, rect=(0, 0, 800, 600), kind='chromium'),
            3: WindowInfo(3, 'Bitwarden - Vault', 'bitwarden.exe', 103, rect=(0, 0, 800, 600)),
            7: WindowInfo(7, 'Sign in - GitHub', 'chromium', 107, rect=(0, 0, 800, 600), kind='chromium'),
        }
        self.trees: dict[int, list[Element]] = {
            1: [
                Element('entry', 'Search', value='', actions=['set_value'], rect=(20, 20, 300, 50)),
                Element('Button', 'Go', actions=['invoke'], rect=(320, 20, 400, 50)),
                Element('Text', 'Status: idle', rect=(20, 80, 260, 110)),
                Element('Button', 'No-Op', actions=['invoke'], rect=(420, 20, 500, 50)),
                Element('Button', 'Pay $49.00', actions=['invoke'], rect=(20, 140, 160, 180)),
                Element('Button', 'Delete account', actions=['invoke'], rect=(200, 140, 360, 180)),
            ],
            2: [
                Element('Document', 'Gmail Compose', rect=(0, 0, 800, 600)),
                Element('entry', 'Message', value='Hello team', actions=['set_value'], rect=(20, 20, 400, 100)),
                Element('Button', 'Send Email', actions=['invoke'], rect=(20, 120, 160, 160)),
            ],
            3: [
                Element('Button', 'Unlock', actions=['invoke'], rect=(20, 20, 140, 60)),
            ],
            7: [
                Element('entry', 'Address and search bar', value='https://github.com/login', rect=(0, 0, 800, 30)),
                Element(
                    'entry',
                    'Email',
                    value='amos@example.com',
                    actions=['set_value'],
                    rect=(100, 100, 400, 130),
                    state={'_page_url': 'https://github.com/login', '_top_url': 'https://github.com/login'},
                ),
                Element(
                    'password text',
                    'Password',
                    value='hunter2-secret-pass',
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
                Element('Button', 'Continue', actions=['invoke'], rect=(100, 260, 220, 300)),
                Element('Document', 'GitHub Login Page', rect=(0, 30, 800, 600)),
            ],
        }
        self.focused: dict[int, str | None] = {1: 'Search', 2: 'Message', 3: None, 7: None}
        self.fg = 99
        self.effects: dict[tuple[int, str], object] = {}
        self.posted: list[tuple] = []
        self.actions_executed: list[tuple] = []
        self.cursor: tuple[int, int] = (50, 50)
        self.bg_color: tuple[int, int, int] = (255, 255, 255)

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
        img = Image.new('RGB', (w.rect[2] - w.rect[0], w.rect[3] - w.rect[1]), self.bg_color)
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
        self.actions_executed.append((element.ref, action, value))
        e = self._find(element.ref)
        if action == 'set_value':
            e.value = value
            self.focused[element.ref[0]] = e.name
        eff = self.effects.get(element.ref)
        if callable(eff):
            eff()

    def focused_element(self, wid):
        target = self.focused.get(wid)
        if not target:
            return None
        return next((e for e in self.elements(wid) if e.name == target), None)

    def post_click(self, wid, x, y, button, double):
        self.posted.append(('click', wid, x, y, button, double))
        self.actions_executed.append(((wid, 'post_click'), button, (x, y)))
        eff = self.effects.get((wid, 'post_click'))
        if callable(eff):
            eff()

    def post_text(self, wid, text):
        self.posted.append(('text', wid, text))
        self.actions_executed.append(((wid, 'post_text'), 'type', text))
        target = self.focused.get(wid)
        for e in self.trees[wid]:
            if e.name == target:
                e.value = (e.value or '') + text
                break

    def post_key(self, wid, key, mods=()):
        self.posted.append(('key', wid, key, tuple(mods)))
        self.actions_executed.append(((wid, f'key:{key}'), 'key', tuple(mods)))
        eff = self.effects.get((wid, f'key:{key}'))
        if callable(eff):
            eff()

    def post_scroll(self, wid, x, y, amount, horizontal=False):
        self.posted.append(('scroll', wid, x, y, amount, horizontal))
        self.actions_executed.append(((wid, 'scroll'), 'scroll', amount))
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
        return self.cursor

    def set_cursor_pos(self, x, y):
        self.cursor = (x, y)

    def send_click(self, x, y, button, double, still_ok):
        self.actions_executed.append(('send_click', x, y))
        return still_ok()

    def send_text(self, text, still_ok):
        self.actions_executed.append(('send_text', text))
        return still_ok()

    def send_key(self, key, mods, still_ok):
        self.actions_executed.append(('send_key', key, mods))
        return still_ok()


def _make_driver(backend: VisionFakeBackend | None = None, *, sandbox: bool = False):
    b = backend or VisionFakeBackend()
    d = Driver(b, sandbox=sandbox)
    d.settle_s = 0
    return d, b


# ── Settings toggle & sandbox-safety invariants ──────────────────────────


def test_fast_hands_enabled_toggle():
    app_settings.override('COGNITRIX_FAST_HANDS', None)
    assert fast_hands_enabled() is True

    for truthy in ('true', 'TRUE', '1', 'yes', 'on', '  True  '):
        app_settings.override('COGNITRIX_FAST_HANDS', truthy)
        assert fast_hands_enabled() is True, truthy

    for falsy in ('false', 'FALSE', '0', 'no', 'off', ' Off '):
        app_settings.override('COGNITRIX_FAST_HANDS', falsy)
        assert fast_hands_enabled() is False, falsy

    app_settings.override('COGNITRIX_FAST_HANDS', None)


def test_vision_loop_modules_have_no_raw_getenv():
    root = Path(__file__).resolve().parents[1]
    core_src = (root / 'cognitrix' / 'computer' / 'vision_loop.py').read_text(encoding='utf-8')
    tool_src = (root / 'cognitrix' / 'tools' / 'vision_loop.py').read_text(encoding='utf-8')
    for name, src in (('computer/vision_loop.py', core_src), ('tools/vision_loop.py', tool_src)):
        assert 'os.getenv' not in src, name
        assert 'os.environ' not in src, name
    # Core module under cognitrix/computer stays sandbox-safe (uses _app_setting).
    assert 'cognitrix.app_settings' not in core_src


# ── resolve_fast_hands_llm ───────────────────────────────────────────────


def test_resolve_fast_hands_llm_provider_defaults_override_and_fallback(monkeypatch):
    app_settings.override('COGNITRIX_FAST_HANDS_MODEL', None)

    # Provider defaults (real LLM instances preserving api_key + clamping reasoning effort).
    google_parent = LLM(provider='google', model='gemini-4-neon', api_key='g-key', reasoning_effort='high')
    google_fast = resolve_fast_hands_llm(google_parent)
    assert google_fast is not google_parent
    assert google_fast.provider == 'google'
    assert 'flash' in google_fast.model.lower()
    assert google_fast.api_key == 'g-key'
    assert google_fast.reasoning_effort in ('minimal', 'low')
    assert google_fast.text_verbosity == 'low'
    assert google_fast.side_for == 'google/gemini-4-neon'

    anthropic_parent = LLM(provider='anthropic', model='claude-opus-5-6', api_key='a-key', reasoning_effort='high')
    anthropic_fast = resolve_fast_hands_llm(anthropic_parent)
    assert anthropic_fast.provider == 'anthropic'
    assert 'haiku' in anthropic_fast.model.lower()
    assert anthropic_fast.api_key == 'a-key'
    assert anthropic_fast.reasoning_effort in ('', 'low')

    openai_parent = LLM(provider='openai', model='gpt-6.2-astra', api_key='o-key', reasoning_effort='high')
    openai_fast = resolve_fast_hands_llm(openai_parent)
    assert openai_fast.provider == 'openai'
    assert 'mini' in openai_fast.model.lower()
    assert openai_fast.api_key == 'o-key'
    assert openai_fast.reasoning_effort == 'low'

    vertex_parent = SimpleNamespace(
        provider='vertex', model='google/gemini-4-neon', reasoning_effort='high', text_verbosity=''
    )
    vertex_fast = resolve_fast_hands_llm(vertex_parent)
    assert vertex_fast.provider == 'vertex'
    assert 'flash' in vertex_fast.model.lower()

    # Model override argument (bare model name preserves parent's provider & api_key).
    ov_bare = resolve_fast_hands_llm(google_parent, model_override='gemini-3.8-flash')
    assert ov_bare.provider == 'google'
    assert ov_bare.model == 'gemini-3.8-flash'
    assert ov_bare.api_key == 'g-key'

    # COGNITRIX_FAST_HANDS_MODEL setting override (provider:model).
    from cognitrix.config import settings as app_cfg

    monkeypatch.setattr(type(app_cfg), 'get_api_key', lambda self, p: 'anth-key' if p == 'anthropic' else '')
    monkeypatch.setattr(type(app_cfg), 'has_api_key', lambda self, p: p == 'anthropic')
    app_settings.override('COGNITRIX_FAST_HANDS_MODEL', 'anthropic:claude-haiku-5-5')
    try:
        from_setting = resolve_fast_hands_llm(openai_parent)
        assert from_setting.provider == 'anthropic'
        assert from_setting.model == 'claude-haiku-5-5'

        # Explicit model_override argument beats COGNITRIX_FAST_HANDS_MODEL.
        from_arg = resolve_fast_hands_llm(openai_parent, model_override='openai:gpt-4.1-mini')
        assert from_arg.provider == 'openai'
        assert from_arg.model == 'gpt-4.1-mini'
        assert from_arg.api_key == 'o-key'
    finally:
        app_settings.override('COGNITRIX_FAST_HANDS_MODEL', None)

    # Fallback to parent_llm when provider has no smaller vision model (e.g. groq / custom).
    groq_parent = LLM(provider='groq', model='openai/gpt-oss-120b', api_key='q-key')
    assert resolve_fast_hands_llm(groq_parent) is groq_parent

    custom_parent = SimpleNamespace(provider='custom-local', model='my-vl-model')
    assert resolve_fast_hands_llm(custom_parent) is custom_parent


# ── Happy path, observe=True reuse, on_progress, max_steps clamp ─────────


async def test_fast_hands_multi_step_happy_path_and_observe_reuse():
    driver, backend = _make_driver()
    look_calls = 0
    orig_look = driver.look

    def counting_look(*args, **kwargs):
        nonlocal look_calls
        look_calls += 1
        return orig_look(*args, **kwargs)

    driver.look = counting_look

    def on_go():
        backend.trees[1][2].name = 'Status: found 3 tasks'
        backend.trees[1].append(Element('Button', 'Open First', actions=['invoke'], rect=(20, 200, 140, 240)))

    backend.effects[(1, 'Go')] = on_go

    decisions = iter([
        {'action': 'set_text', 'element': 0, 'text': 'quarterly', 'label': 'Type search query'},
        {'action': 'click', 'name': 'Go', 'role': 'Button', 'label': 'Run search'},
        {'action': 'done', 'summary': 'Searched for quarterly and loaded 3 tasks.'},
    ])
    seen_obs: list[dict] = []
    progress_events: list[str] = []

    async def vision_caller(obs: dict):
        seen_obs.append(obs)
        return next(decisions)

    runner = FastHandsRunner()
    res = await runner.run(
        driver,
        1,
        'Search for quarterly tasks',
        max_steps=50,  # clamped to 25
        pacing='fast',
        on_progress=progress_events.append,
        vision_caller=vision_caller,
        viewer='agent-1',
    )

    assert isinstance(res, VisionLoopResult)
    assert res.status == 'done'
    assert res.ok is True
    assert res.steps_taken == 2
    assert res.max_steps == 25  # clamped from 50
    assert res.pacing == FAST.name
    assert 'quarterly' in res.summary
    assert res.elapsed_ms >= 0.0
    assert res.final_image_b64 is not None
    assert 'Status: found 3 tasks' in res.diff_text
    assert 'Open First' in res.diff_text
    # driver.look called ONLY ONCE; steps 2 and 3 reused observe=True snapshots!
    assert look_calls == 1
    assert len(seen_obs) == 3
    assert 'quarterly' in seen_obs[1]['diff_text']
    assert 'Open First' in seen_obs[2]['diff_text']
    assert progress_events == ['Type search query', 'Run search', 'Done: Searched for quarterly and loaded 3 tasks.']


# ── Batch step delegation ────────────────────────────────────────────────


async def test_fast_hands_batch_step_delegation():
    driver, backend = _make_driver()
    backend.effects[(1, 'Go')] = lambda: setattr(backend.trees[1][2], 'name', 'Status: batch ok')

    decisions = iter([
        {
            'action': 'batch',
            'label': 'Fill search and click Go',
            'steps': [
                {'action': 'set_text', 'element': 0, 'text': 'skydive', 'expect': {'value_contains': 'skydive'}},
                {'action': 'click', 'name': 'Go', 'role': 'Button', 'expect': {'exists': 'Status: batch ok'}},
            ],
        },
        {'action': 'done', 'summary': 'Batch completed cleanly.'},
    ])

    runner = FastHandsRunner()
    res = await runner.run(
        driver,
        1,
        'Fill search with skydive and click Go',
        vision_caller=lambda obs: next(decisions),
        viewer='v-batch',
    )

    assert res.status == 'done'
    assert res.steps_taken == 1
    assert res.steps[0].action == 'batch'
    assert res.steps[0].ok is True
    assert res.steps[0].batch_steps_completed == 2
    assert backend.trees[1][0].value == 'skydive'
    assert backend.trees[1][2].name == 'Status: batch ok'
    assert 'Status: batch ok' in res.diff_text


# ── ScreenStreamMonitor decision-packet consumption ──────────────────────


async def test_fast_hands_consumes_stream_monitor_decision_packet():
    driver, backend = _make_driver()
    look_calls = 0
    orig_look = driver.look

    def counting_look(*args, **kwargs):
        nonlocal look_calls
        look_calls += 1
        return orig_look(*args, **kwargs)

    driver.look = counting_look

    fake_now = [100.0]
    monitor = ScreenStreamMonitor.from_driver(driver, 1, clock=lambda: fake_now[0], offload_sync=False)
    monitor.capture_once(1)
    # Trigger a visual + a11y change on frame 2 so DecisionPacket carries delta & regions.
    fake_now[0] = 100.2
    backend.bg_color = (220, 235, 255)
    backend.trees[1][2].name = 'Status: updated via stream'
    monitor.capture_once(1)

    observed: list[dict] = []

    def vision_caller(obs: dict):
        observed.append(obs)
        if len(observed) == 1:
            return {'action': 'set_text', 'element': 0, 'text': 'from-stream'}
        return {'action': 'done', 'summary': 'Updated via stream packet'}

    res = await FastHandsRunner().run(
        driver,
        1,
        'Enter text from stream observation',
        stream_monitor=monitor,
        vision_caller=vision_caller,
        viewer='stream-viewer',
    )

    assert res.status == 'done'
    assert look_calls == 0  # step 0 came from stream_monitor, step 1 reused observe=True!
    assert observed[0]['used_stream_packet'] is True
    assert observed[0]['stream_delta'] != ''
    assert len(observed[0]['changed_regions']) >= 1
    assert res.steps[0].used_stream_packet is True
    assert backend.trees[1][0].value == 'from-stream'


# ── Stuck / no-progress detection & repeated errors ──────────────────────


async def test_fast_hands_stuck_no_progress_escalates_after_three_steps():
    driver, _ = _make_driver()
    calls = 0

    def vision_caller(obs: dict):
        nonlocal calls
        calls += 1
        # Keep clicking the No-Op button, which produces zero state change.
        return {'action': 'click', 'element': 3, 'label': f'Attempt {calls}'}

    res = await FastHandsRunner().run(
        driver,
        1,
        'Make something change',
        max_steps=10,
        vision_caller=vision_caller,
    )

    assert res.status == 'escalated'
    assert res.escalation_reason == NO_PROGRESS_REASON
    assert res.steps_taken == 3
    assert calls == 3


async def test_fast_hands_repeated_identical_errors_escalate():
    driver, backend = _make_driver()
    # Give every click a changing title? No — test missing control error repeating 3 times.
    calls = 0

    def vision_caller(obs: dict):
        nonlocal calls
        calls += 1
        return {'action': 'click', 'name': 'NonExistentButton'}

    res = await FastHandsRunner().run(
        driver,
        1,
        'Click missing button',
        max_steps=10,
        vision_caller=vision_caller,
    )

    assert res.status == 'escalated'
    assert res.escalation_reason == NO_PROGRESS_REASON
    assert res.steps_taken == 3
    assert calls == 3


# ── Explicit escalate, malformed JSON retry, exception safety ────────────


async def test_fast_hands_explicit_escalate_and_malformed_json_retry():
    driver, _ = _make_driver()

    # 1. Explicit model escalate.
    res_esc = await FastHandsRunner().run(
        driver,
        1,
        'Solve CAPTCHA',
        vision_caller=lambda obs: {'action': 'escalate', 'reason': 'CAPTCHA requires human'},
    )
    assert res_esc.status == 'escalated'
    assert res_esc.escalation_reason == 'CAPTCHA requires human'
    assert res_esc.steps_taken == 0

    # 2. Malformed JSON once, then valid JSON on retry -> succeeds.
    replies = iter(['not valid json {{{', '```json\n{"action": "done", "summary": "Recovered on retry"}\n```'])
    seen_retry_errors: list[str | None] = []

    def flaky_caller(obs: dict):
        seen_retry_errors.append(obs.get('retry_error'))
        return next(replies)

    res_retry_ok = await FastHandsRunner().run(driver, 1, 'Retry test', vision_caller=flaky_caller)
    assert res_retry_ok.status == 'done'
    assert res_retry_ok.summary == 'Recovered on retry'
    assert seen_retry_errors[0] is None
    assert seen_retry_errors[1] is not None and 'Previous response could not be parsed' in seen_retry_errors[1]

    # 3. Malformed JSON twice -> escalates cleanly.
    res_retry_fail = await FastHandsRunner().run(
        driver,
        1,
        'Always broken',
        vision_caller=lambda obs: 'still garbage',
    )
    assert res_retry_fail.status == 'escalated'
    assert 'Malformed model decision after retry' in (res_retry_fail.escalation_reason or '')

    # 4. Unexpected exception never leaks -> converts to escalated.
    def exploding_caller(obs: dict):
        raise RuntimeError('upstream timeout')

    res_err = await FastHandsRunner().run(driver, 1, 'Boom', vision_caller=exploding_caller)
    assert res_err.status == 'escalated'
    assert 'upstream timeout' in (res_err.escalation_reason or '')


# ── Safety gate: block, escalate, countdown cancelled, mouse takeover ────


async def test_fast_hands_safety_block_and_escalate_never_execute_action():
    # 1. Password manager window -> hard block.
    driver, backend = _make_driver()
    res_block = await FastHandsRunner().run(
        driver,
        3,
        'Unlock vault',
        vision_caller=lambda obs: {'action': 'click', 'element': 0},
    )
    assert res_block.status == 'blocked'
    assert 'password manager' in (res_block.blocked_reason or '').lower()
    assert backend.actions_executed == []

    # 2. Payment button -> escalate (never auto-approved).
    driver2, backend2 = _make_driver()
    res_pay = await FastHandsRunner().run(
        driver2,
        1,
        'Complete checkout',
        vision_caller=lambda obs: {'action': 'click', 'element': 4},  # Pay $49.00
    )
    assert res_pay.status == 'escalated'
    assert 'payment' in (res_pay.escalation_reason or '').lower() or 'escalation' in (res_pay.escalation_reason or '').lower()
    assert backend2.actions_executed == []

    # 3. Permanent delete button -> escalate (never auto-approved).
    driver3, backend3 = _make_driver()
    res_del = await FastHandsRunner().run(
        driver3,
        1,
        'Delete account',
        vision_caller=lambda obs: {'action': 'click', 'element': 5},  # Delete account
    )
    assert res_del.status == 'escalated'
    assert backend3.actions_executed == []

    # 4. Batch containing a payment step is escalated BEFORE executing even step 1!
    driver4, backend4 = _make_driver()
    res_batch_esc = await FastHandsRunner().run(
        driver4,
        1,
        'Fill search and pay',
        vision_caller=lambda obs: {
            'action': 'batch',
            'steps': [
                {'action': 'set_text', 'element': 0, 'text': 'item'},
                {'action': 'click', 'element': 4},
            ],
        },
    )
    assert res_batch_esc.status == 'escalated'
    assert backend4.actions_executed == []


async def test_fast_hands_safety_countdown_cancelled_and_mouse_takeover():
    # 1. Countdown on 'Send Email' cancelled via overlay.cancel_countdown -> status='stopped'.
    driver, backend = _make_driver()
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue = overlay.hub.subscribe()
    try:
        runner = FastHandsRunner(config=FastHandsConfig(countdown_poll_s=0.02))
        task = asyncio.create_task(
            runner.run(
                driver,
                2,
                'Send the drafted email',
                vision_caller=lambda obs: {'action': 'click', 'element': 2},  # Send Email
            )
        )
        ev = await asyncio.wait_for(queue.get(), timeout=2.0)
        assert ev['kind'] == 'countdown'
        overlay.cancel_countdown(ev['countdown_id'])
        res_cancelled = await asyncio.wait_for(task, timeout=2.0)
    finally:
        overlay.hub.unsubscribe(queue)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert res_cancelled.status == 'stopped'
    assert backend.actions_executed == []

    # 2. Countdown aborted by mouse takeover -> status='stopped'.
    driver2, backend2 = _make_driver()
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue2 = overlay.hub.subscribe()
    try:
        runner2 = FastHandsRunner(config=FastHandsConfig(countdown_poll_s=0.02))
        task2 = asyncio.create_task(
            runner2.run(
                driver2,
                2,
                'Send the drafted email',
                vision_caller=lambda obs: {'action': 'click', 'element': 2},
            )
        )
        ev2 = await asyncio.wait_for(queue2.get(), timeout=2.0)
        assert ev2['kind'] == 'countdown'
        # User moves mouse > 24px -> takeover!
        backend2.cursor = (200, 50)
        res_takeover = await asyncio.wait_for(task2, timeout=2.0)
    finally:
        overlay.hub.unsubscribe(queue2)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert res_takeover.status == 'stopped'
    assert 'took over' in (res_takeover.stopped_reason or '').lower() or 'takeover' in (res_takeover.stopped_reason or '').lower()
    assert backend2.actions_executed == []


# ── stop_check and overlay.is_stopped ────────────────────────────────────


async def test_fast_hands_stop_check_and_overlay_is_stopped(monkeypatch):
    driver, backend = _make_driver()
    stopped = [False]

    def vision_caller(obs: dict):
        # User hits Stop right as model decides its action.
        stopped[0] = True
        return {'action': 'click', 'element': 1}

    res = await FastHandsRunner().run(
        driver,
        1,
        'Click Go',
        stop_check=lambda: 'User pressed Stop' if stopped[0] else False,
        vision_caller=vision_caller,
    )
    assert res.status == 'stopped'
    assert 'User pressed Stop' in (res.stopped_reason or '')
    assert backend.actions_executed == []

    # overlay.is_stopped hook when present.
    driver2, backend2 = _make_driver()
    monkeypatch.setattr(overlay, 'is_stopped', lambda agent_id=None: True, raising=False)
    res_overlay_stop = await FastHandsRunner().run(
        driver2,
        1,
        'Click Go',
        vision_caller=lambda obs: {'action': 'click', 'element': 1},
    )
    assert res_overlay_stop.status == 'stopped'
    assert backend2.actions_executed == []


# ── Saved sign-in & password masking BEFORE vision_caller (fail-closed) ──


async def test_fast_hands_masks_secrets_before_vision_caller_and_fails_closed():
    driver, backend = _make_driver(sandbox=True)
    # Mark Email as a field that received a saved sign-in.
    computer_tools._filled_fields(driver).setdefault(7, set()).add(
        ('entry', 'email', 'https://github.com/login')
    )
    secrets = ['amos@example.com', 'hunter2-secret-pass', 'glpat-not-for-browsers']

    def mask_controls_cb(elements):
        hidden = computer_tools._hidden_controls(driver, 7, elements, secrets)
        masked = computer_tools._mask_elements(elements, hidden, secrets)
        return masked, hidden

    def mask_image_cb(image, snap, elements, hidden):
        return computer_tools._mask_image(image, snap, elements, hidden)

    captured_obs: list[dict] = []

    def inspect_and_finish(obs: dict):
        captured_obs.append(obs)
        return {'action': 'done', 'summary': 'Verified masked sign-in screen'}

    res = await FastHandsRunner().run(
        driver,
        7,
        'Inspect sign-in screen',
        mask_controls=mask_controls_cb,
        mask_image=mask_image_cb,
        vision_caller=inspect_and_finish,
    )

    assert res.status == 'done'
    assert len(captured_obs) == 1
    obs = captured_obs[0]

    # 1. Accessibility elements & controls_text contain ZERO secret values.
    for secret in ('amos@example.com', 'hunter2-secret-pass', 'glpat-not-for-browsers'):
        assert secret not in obs['controls_text']
        assert secret not in obs['diff_text']
        for el in obs['elements']:
            assert secret not in (el.value or '')
            assert secret not in (el.name or '')

    # 2. Screenshot bytes passed to vision_caller already have ALL secret rects masked (128, 128, 128)!
    assert obs['image_bytes'] is not None
    img = Image.open(io.BytesIO(obs['image_bytes']))
    assert img.getpixel((250, 115)) == (128, 128, 128)  # Email (saved sign-in)
    assert img.getpixel((250, 165)) == (128, 128, 128)  # Password (password text role)
    assert img.getpixel((250, 215)) == (128, 128, 128)  # API key (saved prefix)
    assert img.getpixel((250, 450)) == (255, 255, 255)  # Unmasked background

    # 3. Fail-closed when mask_controls raises -> vision_caller is NEVER invoked.
    called_on_ctrl_fail = []

    def bad_mask_controls(_els):
        raise RuntimeError('masking broken')

    res_ctrl_fail = await FastHandsRunner().run(
        driver,
        7,
        'Should fail closed',
        mask_controls=bad_mask_controls,
        vision_caller=lambda o: called_on_ctrl_fail.append(o) or {'action': 'done'},
    )
    assert res_ctrl_fail.status == 'escalated'
    assert 'fail-closed' in (res_ctrl_fail.escalation_reason or '').lower()
    assert called_on_ctrl_fail == []

    # 4. Fail-closed when mask_image raises -> vision_caller is NEVER invoked.
    called_on_img_fail = []

    def bad_mask_image(image, snap, elements, hidden):
        raise RuntimeError('image masking broken')

    res_img_fail = await FastHandsRunner().run(
        driver,
        7,
        'Should fail closed on image mask',
        mask_controls=mask_controls_cb,
        mask_image=bad_mask_image,
        vision_caller=lambda o: called_on_img_fail.append(o) or {'action': 'done'},
    )
    assert res_img_fail.status == 'escalated'
    assert 'fail-closed' in (res_img_fail.escalation_reason or '').lower()
    assert called_on_img_fail == []


# ── do_in_window tool: disabled fallback, secret rejection, multimodal, timing


async def test_do_in_window_disabled_and_secret_rejection(monkeypatch):
    driver, backend = _make_driver()
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])

    # 1. Disabled via COGNITRIX_FAST_HANDS='false'.
    app_settings.override('COGNITRIX_FAST_HANDS', 'false')
    try:
        disabled = await do_in_window.run(window_id='1', goal='Click Go')
    finally:
        app_settings.override('COGNITRIX_FAST_HANDS', None)
    assert disabled.outcome is not None
    assert disabled.outcome.status == 'error'
    assert disabled.outcome.error is not None
    assert disabled.outcome.error.code == 'fast_hands_disabled'
    assert 'run_action_plan' in disabled.content

    # 2. Reject {{secret:...}} placeholders in goal.
    refused = await do_in_window.run(window_id='7', goal='Fill password with {{secret:GITHUB.password}}')
    assert refused.outcome is not None
    assert refused.outcome.status == 'error'
    assert refused.outcome.error is not None
    assert refused.outcome.error.code == 'sign_in'
    assert backend.actions_executed == []


async def test_do_in_window_multimodal_return_masking_and_timing(monkeypatch):
    driver, backend = _make_driver(sandbox=True)
    computer_tools._filled_fields(driver).setdefault(7, set()).add(
        ('entry', 'email', 'https://github.com/login')
    )
    backend.effects[(7, 'post_click')] = lambda: backend.trees[7].append(
        Element('Text', 'Step 2 Ready', rect=(100, 340, 260, 370))
    )
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(
        computer_tools,
        '_saved_values',
        lambda: ['amos@example.com', 'hunter2-secret-pass', 'glpat-not-for-browsers'],
    )

    class FakeFastHandsLLM:
        def __init__(self) -> None:
            self.provider = 'custom-fast'
            self.model = 'fast-vision-test'
            self.calls: list[list[dict]] = []
            self._replies = iter([
                json.dumps({'action': 'click', 'element': 4, 'label': 'Click Continue'}),
                json.dumps({'action': 'done', 'summary': 'Clicked Continue and reached Step 2.'}),
            ])

        async def __call__(self, prompt, stream=False, tools=None, **kwds):
            self.calls.append(prompt)
            return LLMResponse(chunks=[next(self._replies)])

    fake_llm = FakeFastHandsLLM()
    parent = SimpleNamespace(id='agent-vh', name='Helper', llm=fake_llm)

    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-vh', agent_id='agent-vh'))
    timing_token = timing.start_turn()
    img_token, images = misc.start_image_collection()
    try:
        # Run through ResilientToolManager to verify single-count timing + validation with str window_id.
        got = await ResilientToolManager().run_tool(
            do_in_window,
            {'window_id': '7', 'goal': 'Click Continue', 'max_steps': 5, 'pacing': 'fast', 'parent': parent},
            max_retries=1,
            attempt_recovery=False,
        )
        assert got.success is True
        result = got.data
        assert result.outcome is not None and result.outcome.status == 'success'
        assert 'Status: done' in result.content
        assert 'Clicked Continue and reached Step 2.' in result.content
        assert 'Step 2 Ready' in result.content
        assert 'Screenshot attached.' in result.content
        # Secrets must never appear in tool output or in prompts sent to fast-hands LLM.
        for secret in ('amos@example.com', 'hunter2-secret-pass', 'glpat-not-for-browsers'):
            assert secret not in result.content
            for prompt in fake_llm.calls:
                for msg in prompt:
                    if msg.get('type') == 'text':
                        assert secret not in str(msg.get('content') or '')

        # Final screenshot queued via queue_image is masked!
        assert len(images) == 1
        final_img = Image.open(io.BytesIO(base64.b64decode(images[0].split(',', 1)[1])))
        snap = driver._snapshots[7]
        cx = round((250 - snap.origin[0]) / snap.scale)
        cy_email = round((115 - snap.origin[1]) / snap.scale)
        cy_pw = round((165 - snap.origin[1]) / snap.scale)
        cy_key = round((215 - snap.origin[1]) / snap.scale)
        cy_bg = round((450 - snap.origin[1]) / snap.scale)
        assert final_img.getpixel((cx, cy_email)) == (128, 128, 128)
        assert final_img.getpixel((cx, cy_pw)) == (128, 128, 128)
        assert final_img.getpixel((cx, cy_key)) == (128, 128, 128)
        assert final_img.getpixel((cx, cy_bg)) == (255, 255, 255)

        # Timing recorded exactly once (no double counting between ResilientToolManager and do_in_window).
        summary = timing.turn_summary()
        assert summary is not None and summary['actions'] == 1

        # Direct call (outside ResilientToolManager) ALSO records timing in active TurnStats.
        fake_llm_direct = FakeFastHandsLLM()
        fake_llm_direct._replies = iter([json.dumps({'action': 'escalate', 'reason': 'Needs brain model'})])
        parent2 = SimpleNamespace(id='agent-vh', name='Helper', llm=fake_llm_direct)
        direct = await do_in_window.run(window_id=7, goal='Check status', parent=parent2)
        assert direct.outcome is not None and direct.outcome.status == 'error'
        assert direct.outcome.error is not None and direct.outcome.error.code == 'vision_loop_escalated'
        assert 'Needs brain model' in direct.content
        summary2 = timing.turn_summary()
        assert summary2 is not None and summary2['actions'] == 2
    finally:
        misc.end_image_collection(img_token)
        timing.end_turn(timing_token)
        set_execution_context(ToolExecutionContext())


def test_parse_vision_action_aliases_and_validation():
    a = parse_vision_action({'action': 'click_element', 'index': 2, 'narration': 'Press Go'})
    assert isinstance(a, VisionAction)
    assert a.action == 'click' and a.element == 2 and a.label == 'Press Go'

    b = parse_vision_action('{"action": "press_key", "key": "enter"}')
    assert b.action == 'press_key' and b.keys == 'enter'

    with pytest.raises(ValueError):
        parse_vision_action({'action': 'unknown_op'})

    with pytest.raises(ValueError):
        parse_vision_action({'action': 'batch', 'steps': []})


async def test_fast_hands_custom_safety_check_and_max_steps_exhaustion():
    driver, backend = _make_driver()

    # Custom safety_check returning 'block' stops immediately.
    res_blk = await FastHandsRunner().run(
        driver,
        1,
        'Click Go',
        safety_check=lambda action, label, role, value: ('block', 'Custom policy block'),
        vision_caller=lambda obs: {'action': 'click', 'element': 1},
    )
    assert res_blk.status == 'blocked'
    assert res_blk.blocked_reason == 'Custom policy block'
    assert backend.actions_executed == []

    # Custom safety_check returning 'escalate' escalates immediately.
    res_esc = await FastHandsRunner().run(
        driver,
        1,
        'Click Go',
        safety_check=lambda action, label: ('escalate', 'Needs manager review'),
        vision_caller=lambda obs: {'action': 'click', 'element': 1},
    )
    assert res_esc.status == 'escalated'
    assert res_esc.escalation_reason == 'Needs manager review'
    assert backend.actions_executed == []

    # max_steps exhaustion escalates cleanly after executing max_steps actions.
    step_num = [0]

    def mutating_caller(obs: dict):
        step_num[0] += 1
        return {'action': 'set_text', 'element': 0, 'text': f'val-{step_num[0]}'}

    res_max = await FastHandsRunner().run(
        driver,
        1,
        'Keep editing forever',
        max_steps=2,
        vision_caller=mutating_caller,
    )
    assert res_max.status == 'escalated'
    assert res_max.steps_taken == 2
    assert 'Reached max_steps limit (2)' in (res_max.escalation_reason or '')


# ── Audit fix regressions (B1, H2, H3/Codex P1 #2, H13, M14, L8) ────────


def test_vision_loop_modules_do_not_eagerly_import_pil():
    import subprocess
    import sys

    code = (
        'import json, sys\n'
        'import cognitrix.computer.vision_loop\n'
        'import cognitrix.tools.vision_loop\n'
        "print(json.dumps([m for m in ('PIL', 'PIL.Image', 'PIL.ImageDraw') if m in sys.modules]))\n"
    )
    out = subprocess.run([sys.executable, '-W', 'ignore', '-c', code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-1000:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []


async def test_h2_disallows_use_screen_on_live_desktop_and_rejects_browser_or_paired_pc(monkeypatch):
    # 1. Single action use_screen=True on live desktop (sandbox=False) escalates without acting.
    driver, backend = _make_driver(sandbox=False)
    res_single = await FastHandsRunner().run(
        driver,
        1,
        'Click Go with screen',
        vision_caller=lambda obs: {'action': 'click', 'element': 1, 'use_screen': True},
    )
    assert res_single.status == 'escalated'
    assert 'use_screen' in (res_single.escalation_reason or '')
    assert backend.actions_executed == []

    # 2. Batch with any step use_screen=True on live desktop escalates before step 0!
    driver2, backend2 = _make_driver(sandbox=False)
    res_batch = await FastHandsRunner().run(
        driver2,
        1,
        'Fill search and press enter on screen',
        vision_caller=lambda obs: {
            'action': 'batch',
            'steps': [
                {'action': 'set_text', 'element': 0, 'text': 'hello'},
                {'action': 'press_key', 'keys': 'enter', 'use_screen': True},
            ],
        },
    )
    assert res_batch.status == 'escalated'
    assert 'use_screen' in (res_batch.escalation_reason or '')
    assert backend2.actions_executed == []

    # 3. Sandbox desktop (sandbox=True) permits use_screen=True.
    driver3, backend3 = _make_driver(sandbox=True)
    replies = iter([
        {'action': 'press_key', 'keys': 'enter', 'use_screen': True},
        {'action': 'done', 'summary': 'Pressed enter in sandbox'},
    ])
    res_sb = await FastHandsRunner().run(driver3, 1, 'Press enter', vision_caller=lambda obs: next(replies))
    assert res_sb.status == 'done'

    # 4. do_in_window fails clearly for linked browser or paired PC turns.
    called_driver = []
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': called_driver.append(computer) or driver)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])

    res_browser_arg = await do_in_window.run(window_id='1', goal='Click Go', computer='browser')
    assert res_browser_arg.outcome is not None and res_browser_arg.outcome.error.code == 'unsupported'
    assert 'browser' in res_browser_arg.content.lower()

    set_execution_context(ToolExecutionContext(user_id='u1', browser='ext-browser-1'))
    try:
        res_browser_ctx = await do_in_window.run(window_id='1', goal='Click Go', computer='person')
    finally:
        set_execution_context(ToolExecutionContext())
    assert res_browser_ctx.outcome is not None and res_browser_ctx.outcome.error.code == 'unsupported'

    set_execution_context(ToolExecutionContext(user_id='u1', device='dev:paired-pc'))
    try:
        res_paired_ctx = await do_in_window.run(window_id='1', goal='Click Go')
    finally:
        set_execution_context(ToolExecutionContext())
    assert res_paired_ctx.outcome is not None and res_paired_ctx.outcome.error.code == 'unsupported'
    assert 'paired pc' in res_paired_ctx.content.lower()
    assert called_driver == []


async def test_h3_focused_element_safety_and_mid_batch_countdown_stop_and_custom_safety(monkeypatch):
    from cognitrix.computer.vision_loop import _resolve_target_element

    # 1. Focused password field blocks raw typing / set_text with element=None (both via backend.focused_element and elements state).
    driver, backend = _make_driver()
    backend.focused[7] = 'Password'
    res_pw_type = await FastHandsRunner().run(
        driver,
        7,
        'Type password',
        vision_caller=lambda obs: {'action': 'type', 'text': 'super-secret-raw'},
    )
    assert res_pw_type.status == 'blocked'
    assert backend.actions_executed == []

    # Fallback to focused item in elements when backend.focused_element is absent (RemoteDriver-style).
    els_with_focus = [
        Element('entry', 'Search', rect=(0, 0, 100, 30)),
        Element('password text', 'Password', state={'focused': True}, rect=(0, 40, 100, 70)),
    ]
    idx, el = _resolve_target_element(VisionAction(action='set_text', text='raw'), els_with_focus, None)
    assert idx == 1 and el is els_with_focus[1]

    # Focused payment button escalates press_key('enter')!
    driver_pay, backend_pay = _make_driver()
    backend_pay.focused[1] = 'Pay $49.00'
    res_pay_key = await FastHandsRunner().run(
        driver_pay,
        1,
        'Confirm payment',
        vision_caller=lambda obs: {'action': 'press_key', 'keys': 'enter'},
    )
    assert res_pay_key.status == 'escalated'
    assert backend_pay.actions_executed == []

    # 2. Codex P1 #2: Mid-batch countdown revealed AFTER step 0 halts cleanly before step 1 and runs cancelable countdown!
    driver_cd, backend_cd = _make_driver()

    def reveal_send_button():
        backend_cd.trees[1][2] = Element('Button', 'Send Email', actions=['invoke'], rect=(20, 80, 160, 120))

    backend_cd.effects[(1, 'Go')] = reveal_send_button
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue = overlay.hub.subscribe()
    try:
        runner = FastHandsRunner(config=FastHandsConfig(countdown_poll_s=0.02))
        task = asyncio.create_task(
            runner.run(
                driver_cd,
                1,
                'Open compose and send',
                vision_caller=lambda obs: {
                    'action': 'batch',
                    'steps': [
                        {'action': 'click', 'element': 1},  # clicks Go -> reveals Send Email at [2]
                        {'action': 'click', 'element': 2},  # now Send Email -> mid-batch countdown!
                    ],
                },
            )
        )
        ev = None
        for _ in range(10):
            cand = await asyncio.wait_for(queue.get(), timeout=2.0)
            if cand.get('kind') == 'countdown':
                ev = cand
                break
        assert ev is not None and ev['kind'] == 'countdown'
        overlay.cancel_countdown(ev['countdown_id'])
        res_mid_cancel = await asyncio.wait_for(task, timeout=2.0)
    finally:
        overlay.hub.unsubscribe(queue)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert res_mid_cancel.status == 'stopped'
    # Step 0 (Go) ran, step 1 (Send Email) NEVER ran!
    assert any(ref == (1, 'Go') for ref, _, _ in backend_cd.actions_executed)
    assert not any(ref == (1, 'Send Email') for ref, _, _ in backend_cd.actions_executed)

    # Same mid-batch countdown, when NOT cancelled (short duration), resumes and executes step 1!
    driver_cd_ok, backend_cd_ok = _make_driver()
    backend_cd_ok.effects[(1, 'Go')] = lambda: backend_cd_ok.trees[1].__setitem__(
        2, Element('Button', 'Send Email', actions=['invoke'], rect=(20, 80, 160, 120))
    )
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '0.05')
    try:
        replies = iter([
            {
                'action': 'batch',
                'steps': [
                    {'action': 'click', 'element': 1},
                    {'action': 'click', 'element': 2},
                ],
            },
            {'action': 'done', 'summary': 'Sent after countdown'},
        ])
        res_mid_ok = await FastHandsRunner(config=FastHandsConfig(countdown_poll_s=0.01)).run(
            driver_cd_ok, 1, 'Open and send', vision_caller=lambda obs: next(replies)
        )
    finally:
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert res_mid_ok.status == 'done'
    assert res_mid_ok.steps[0].batch_steps_completed == 2
    assert any(ref == (1, 'Send Email') for ref, _, _ in backend_cd_ok.actions_executed)

    # 3. Caller-provided safety_check enforced mid-batch (when step 0 reveals target matching custom rule).
    driver_cs, backend_cs = _make_driver()
    backend_cs.effects[(1, 'Go')] = lambda: backend_cs.trees[1].__setitem__(
        2, Element('Button', 'Forbidden Action', actions=['invoke'], rect=(20, 80, 160, 120))
    )

    async def custom_policy(action, label):
        if 'Forbidden Action' in label:
            return ('block', 'Blocked by custom mid-batch policy')
        return 'allow'

    res_cs = await FastHandsRunner().run(
        driver_cs,
        1,
        'Click Go then forbidden',
        safety_check=custom_policy,
        vision_caller=lambda obs: {
            'action': 'batch',
            'steps': [
                {'action': 'click', 'element': 1},
                {'action': 'click', 'element': 2},
            ],
        },
    )
    assert res_cs.status == 'blocked'
    assert 'custom mid-batch policy' in (res_cs.blocked_reason or '')
    assert not any(ref == (1, 'Forbidden Action') for ref, _, _ in backend_cs.actions_executed)

    # 4. _sync_batch_stop checks overlay.is_stopped() AND driver._stopped mid-batch!
    driver_st, backend_st = _make_driver()
    stopped_flag = [False]
    backend_st.effects[(1, 'Go')] = lambda: stopped_flag.__setitem__(0, True)
    monkeypatch.setattr(overlay, 'is_stopped', lambda agent_id=None: stopped_flag[0], raising=False)
    res_ov_batch = await FastHandsRunner().run(
        driver_st,
        1,
        'Two clicks',
        vision_caller=lambda obs: {
            'action': 'batch',
            'steps': [
                {'action': 'click', 'element': 1},
                {'action': 'click', 'element': 3},
            ],
        },
    )
    assert res_ov_batch.status == 'stopped'
    assert not any(ref == (1, 'No-Op') for ref, _, _ in backend_st.actions_executed)
    monkeypatch.delattr(overlay, 'is_stopped', raising=False)

    driver_ds, backend_ds = _make_driver()
    backend_ds.effects[(1, 'Go')] = lambda: setattr(driver_ds, '_stopped', True)
    res_ds_batch = await FastHandsRunner().run(
        driver_ds,
        1,
        'Two clicks with driver._stopped',
        vision_caller=lambda obs: {
            'action': 'batch',
            'steps': [
                {'action': 'click', 'element': 1},
                {'action': 'click', 'element': 3},
            ],
        },
    )
    assert res_ds_batch.status == 'stopped'
    assert not any(ref == (1, 'No-Op') for ref, _, _ in backend_ds.actions_executed)


async def test_h13_screenshot_size_in_prompt_and_gemini_normalized_coords():
    driver, backend = _make_driver()

    class FakeGeminiLLM:
        def __init__(self) -> None:
            self.provider = 'google'
            self.model = 'gemini-3.5-flash-lite'
            self.prompts: list[list[dict]] = []
            self._replies = iter([
                json.dumps({'action': 'click', 'x': 500, 'y': 500}),
                json.dumps({
                    'action': 'batch',
                    'steps': [
                        {'action': 'click', 'x': 250, 'y': 500},
                        {'action': 'type', 'text': 'hi', 'x': 500, 'y': 250},
                    ],
                }),
                json.dumps({'action': 'done', 'summary': 'Clicked converted coords'}),
            ])

        async def __call__(self, prompt, stream=False, tools=None, **kwds):
            self.prompts.append(prompt)
            return LLMResponse(chunks=[next(self._replies)])

    gemini_llm = FakeGeminiLLM()
    res = await FastHandsRunner(llm=gemini_llm).run(driver, 1, 'Click center and type', max_steps=5)
    assert res.status == 'done'

    # Prompt includes Screenshot size: 800x600 pixels and 0-1000 instructions.
    first_user_text = next(m['content'] for m in gemini_llm.prompts[0] if m['role'] == 'user' and m['type'] == 'text')
    assert 'Screenshot size: 800x600 pixels' in first_user_text
    assert '0-1000' in first_user_text

    # Click at (500, 500) normalized on 800x600 -> pixel (400, 300)!
    # Batch click at (250, 500) -> (200, 300); batch type click at (500, 250) -> (400, 150)!
    clicks = [(entry[2], entry[3]) for entry in backend.posted if entry[0] == 'click']
    assert (400, 300) in clicks
    assert (200, 300) in clicks
    assert (400, 150) in clicks

    # Non-Gemini (e.g. OpenAI / Vertex Grok) keeps raw pixel coordinates.
    driver2, backend2 = _make_driver()

    class FakeOpenAILLM:
        def __init__(self) -> None:
            self.provider = 'openai'
            self.model = 'gpt-5.4-mini'
            self.prompts: list[list[dict]] = []
            self._replies = iter([
                json.dumps({'action': 'click', 'x': 123, 'y': 234}),
                json.dumps({'action': 'done', 'summary': 'Clicked raw pixels'}),
            ])

        async def __call__(self, prompt, stream=False, tools=None, **kwds):
            self.prompts.append(prompt)
            return LLMResponse(chunks=[next(self._replies)])

    oai_llm = FakeOpenAILLM()
    res2 = await FastHandsRunner(llm=oai_llm).run(driver2, 1, 'Click pixel', max_steps=4)
    assert res2.status == 'done'
    oai_text = next(m['content'] for m in oai_llm.prompts[0] if m['role'] == 'user' and m['type'] == 'text')
    assert 'Screenshot size: 800x600 pixels' in oai_text
    assert '0-1000' not in oai_text
    oai_clicks = [(entry[2], entry[3]) for entry in backend2.posted if entry[0] == 'click']
    assert (123, 234) in oai_clicks


async def test_m14_clone_uuid_turn_overrides_harness_none_timeouts_and_remote_progress(monkeypatch):
    from cognitrix.computer import CONFIRMED, ActionResult, Snapshot
    from cognitrix.providers import side
    from cognitrix.providers.base import turn_fast_mode, turn_reasoning_effort

    # 1. Cloned LLM gets a fresh UUID id so turn_llm_override cannot hijack it.
    parent = LLM(provider='google', model='gemini-4-neon', api_key='g-key', reasoning_effort='high')
    cloned = resolve_fast_hands_llm(parent)
    assert cloned is not parent
    assert cloned.id != parent.id
    assert len(cloned.id) >= 32

    # 2. CLI harness with no API twin returns None when host CLIs are denied
    # or when harness preference is disabled (never spawns a CLI subprocess).
    from cognitrix.common.process_security import HostProcessMode

    monkeypatch.setattr(side, 'background_llm', lambda llm: (None, 'no api key'))
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.DENY)
    cli_parent = LLM(provider='claude-code', model='claude-sonnet-5-5')
    assert resolve_fast_hands_llm(cli_parent) is None

    # 3. _default_vision_call resets turn_reasoning_effort and turn_fast_mode around await llm(...).
    observed_turn_state: list[tuple] = []

    class InspectingLLM:
        provider = 'openai'
        model = 'gpt-5.4-mini'

        async def __call__(self, prompt, stream=False, tools=None, **kwds):
            observed_turn_state.append((turn_reasoning_effort.get(), turn_fast_mode.get()))
            return LLMResponse(chunks=[json.dumps({'action': 'done', 'summary': 'ok'})])

    driver, _ = _make_driver()
    t_eff = turn_reasoning_effort.set('xhigh')
    t_fast = turn_fast_mode.set(True)
    try:
        res_ctx = await FastHandsRunner(llm=InspectingLLM()).run(driver, 1, 'Check turn contextvars')
        assert res_ctx.status == 'done'
        assert observed_turn_state == [(None, None)]
        # Restored cleanly afterward.
        assert turn_reasoning_effort.get() == 'xhigh'
        assert turn_fast_mode.get() is True
    finally:
        turn_reasoning_effort.reset(t_eff)
        turn_fast_mode.reset(t_fast)

    # 4. step_timeout_s and max_elapsed_s guards.
    default_cfg = FastHandsConfig()
    assert default_cfg.step_timeout_s == 45.0
    assert default_cfg.max_elapsed_s == 180.0

    async def slow_caller(obs):
        await asyncio.sleep(0.5)
        return {'action': 'done'}

    res_step_to = await FastHandsRunner(config=FastHandsConfig(step_timeout_s=0.05)).run(
        driver, 1, 'Hang step', vision_caller=slow_caller
    )
    assert res_step_to.status == 'escalated'
    assert 'timed out' in (res_step_to.escalation_reason or '').lower()

    async def slightly_slow_step(obs):
        await asyncio.sleep(0.04)
        return {'action': 'set_text', 'element': 0, 'text': f"step-{obs['step']}"}

    res_total_to = await FastHandsRunner(
        config=FastHandsConfig(step_timeout_s=5.0, max_elapsed_s=0.07)
    ).run(driver, 1, 'Exceed total duration', max_steps=10, vision_caller=slightly_slow_step)
    assert res_total_to.status == 'escalated'
    assert 'max_elapsed_s' in (res_total_to.escalation_reason or '')

    # 5. RemoteDriver without backend.elements and with elements_after=None refreshes via driver.look
    # instead of falsely tripping no_progress_streak.
    class LegacyRemoteDriver:
        sandbox = True

        def __init__(self) -> None:
            self.backend = SimpleNamespace(window=lambda wid: WindowInfo(wid, 'Remote App', 'app', 1, rect=(0, 0, 400, 300)))
            self._snapshots: dict[int, Snapshot] = {}
            self._seen: dict = {}
            self.counter = 0

        def look(self, wid, query=None, limit=60, viewer=None):
            img = Image.new('RGB', (400, 300), (255, 255, 255))
            els = [
                Element('Button', 'Next', actions=['invoke'], rect=(10, 10, 100, 40)),
                Element('Text', f'Step {self.counter}', rect=(10, 50, 150, 80)),
            ]
            snap = Snapshot(f's{self.counter}', wid, els, (0, 0), (400, 300), 1.0)
            self._snapshots[wid] = snap
            return img, snap, list(enumerate(els)), ''

        def act_on_element(self, wid, idx, action='click', **kwargs):
            self.counter += 1
            # Legacy worker returns ActionResult without elements_after!
            return ActionResult(CONFIRMED, f'Clicked step {self.counter}')

    legacy_remote = LegacyRemoteDriver()
    steps_seen = [0]

    def drive_four_steps(obs):
        steps_seen[0] += 1
        if steps_seen[0] <= 4:
            return {'action': 'click', 'element': 0}
        return {'action': 'done', 'summary': 'Completed 4 remote steps'}

    res_remote = await FastHandsRunner().run(
        legacy_remote, 1, 'Advance 4 steps on legacy remote', max_steps=6, vision_caller=drive_four_steps
    )
    assert res_remote.status == 'done'
    assert res_remote.steps_taken == 4


async def test_l8_scrubs_saved_secrets_from_recent_history_and_steps():
    driver, backend = _make_driver(sandbox=True)
    secret_val = 'MyUltraSecretPass99!'

    # Simulate a driver whose set_text message echoes a secret value back.
    orig_set_text = driver.set_text

    def leaky_set_text(*args, **kwargs):
        res = orig_set_text(*args, **kwargs)
        res.message = f"The field reads '{secret_val}', not the expected text."
        return res

    driver.set_text = leaky_set_text

    seen_histories: list[list[dict]] = []

    def caller(obs):
        seen_histories.append(obs['history'])
        if obs['step'] == 1:
            return {'action': 'set_text', 'element': 0, 'text': 'benign'}
        return {'action': 'done', 'summary': 'Finished'}

    res = await FastHandsRunner().run(
        driver,
        1,
        'Update search field',
        secrets=[secret_val],
        vision_caller=caller,
    )
    assert res.status == 'done'
    assert len(seen_histories) == 2
    assert len(seen_histories[1]) == 1
    assert secret_val not in seen_histories[1][0]['message']
    assert '[saved sign-in hidden]' in seen_histories[1][0]['message']
    assert secret_val not in res.trace_text()


async def test_m15_do_in_window_wires_optional_screen_stream_with_clean_teardown(monkeypatch):
    from cognitrix.computer.screen_stream import ScreenStreamMonitor

    driver, _ = _make_driver(sandbox=True)
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])

    events: list[str] = []
    orig_start = ScreenStreamMonitor.start
    orig_stop = ScreenStreamMonitor.stop
    orig_drop = ScreenStreamMonitor.drop_window

    async def tracked_start(self, window_id=None):
        events.append('start')
        return await orig_start(self, window_id)

    async def tracked_stop(self):
        events.append('stop')
        return await orig_stop(self)

    def tracked_drop(self, window_id):
        events.append('drop')
        return orig_drop(self, window_id)

    monkeypatch.setattr(ScreenStreamMonitor, 'start', tracked_start)
    monkeypatch.setattr(ScreenStreamMonitor, 'stop', tracked_stop)
    monkeypatch.setattr(ScreenStreamMonitor, 'drop_window', tracked_drop)

    class OneShotLLM:
        provider = 'custom-fast'
        model = 'fast-vision-test'

        async def __call__(self, prompt, stream=False, tools=None, **kwds):
            return LLMResponse(chunks=[json.dumps({'action': 'done', 'summary': 'All done'})])

    parent = SimpleNamespace(id='agent-ss', name='Helper', llm=OneShotLLM())
    app_settings.override('COGNITRIX_SCREEN_STREAM_FPS', '5')
    try:
        out = await do_in_window.run(window_id='1', goal='Finish', parent=parent)
        assert out.outcome is not None and out.outcome.status == 'success'
        assert events == ['start', 'stop', 'drop']

        # When COGNITRIX_SCREEN_STREAM_FPS is 0, stream monitor is skipped.
        events.clear()
        app_settings.override('COGNITRIX_SCREEN_STREAM_FPS', '0')
        out2 = await do_in_window.run(window_id='1', goal='Finish without stream', parent=parent)
        assert out2.outcome is not None and out2.outcome.status == 'success'
        assert events == []
    finally:
        app_settings.override('COGNITRIX_SCREEN_STREAM_FPS', None)
