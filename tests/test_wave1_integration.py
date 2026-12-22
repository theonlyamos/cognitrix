"""Cross-module Wave 1 integration wiring tests (items 1–7)."""
from __future__ import annotations

import ast
import asyncio
import contextvars
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix import app_settings
from cognitrix.agents.base import _DESKTOP_TOOL_NAMES
from cognitrix.api.routes import agents as agent_routes
from cognitrix.computer import (
    CONFIRMED,
    ActionResult,
    Driver,
    Element,
    WindowInfo,
    overlay,
    safety,
    screen_stream,
)
from cognitrix.computer.pacing import (
    FAST,
    turn_action_pacing,
)
from cognitrix.computer.sandbox import result_from_dict, result_to_dict
from cognitrix.computer.sandbox.client import RemoteDriver
from cognitrix.computer.sandbox.worker import Worker
from cognitrix.memory import saved as memory_saved
from cognitrix.memory.speculative import (
    KIND_KNOWLEDGE,
    KIND_MEMORY,
    SpeculativeLookupCache,
    active_speculative_cache,
)
from cognitrix.providers.base import turn_service_tier
from cognitrix.safety.destructive_ops import (
    _DESKTOP_CONTROL,
    _KNOWN_LOW,
    _SANDBOX_WINDOW_TOOLS,
    DestructiveOpDetector,
    RiskLevel,
)
from cognitrix.tools import computer as computer_tools
from cognitrix.tools import knowledge as knowledge_tools
from cognitrix.tools.memory import memory as memory_tool
from cognitrix.tools.base import ToolManager, clear_tool_cache
from cognitrix.tools.utils import (
    ToolExecutionContext,
    reset_execution_context,
    set_execution_context,
)
from tests.test_computer_act_observe import ObserveFakeBackend

ROOT = Path(__file__).resolve().parents[1]


# ── Item 1: agents.py pacing lookup & normalize_pacing compatibility ─────


def test_agents_pacing_importlib_and_normalize_pacing_compat(monkeypatch):
    # Even with cognitrix.computer already imported, importlib reads sys.modules['cognitrix.computer.pacing'].
    import cognitrix.computer  # noqa: F401

    fake_var: contextvars.ContextVar[str | None] = contextvars.ContextVar('wave1_pacing_var', default=None)
    fake_mod = types.ModuleType('cognitrix.computer.pacing')
    fake_mod.turn_action_pacing = fake_var  # type: ignore[attr-defined]
    fake_mod.PACING_NAMES = ('deliberate', 'balanced', 'fast')  # type: ignore[attr-defined]
    calls: list[str] = []
    fake_mod.normalize_pacing = lambda v: calls.append(str(v)) or str(v).strip().lower()  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, 'cognitrix.computer.pacing', fake_mod)
    assert agent_routes._get_turn_action_pacing_var() is fake_var
    assert agent_routes.normalize_action_pacing('  Fast ') == 'fast'
    assert calls == ['fast']
    # Empty/unknown values still normalize to '' (never coerced to 'balanced').
    assert agent_routes.normalize_action_pacing('') == ''
    assert agent_routes.normalize_action_pacing('turbo') == ''
    assert agent_routes.normalize_action_pacing(None) == ''

    # ImportError fallback returns None cleanly.
    monkeypatch.setitem(sys.modules, 'cognitrix.computer.pacing', None)
    assert agent_routes._get_turn_action_pacing_var() is None
    assert agent_routes.normalize_action_pacing('deliberate') == 'deliberate'
    assert agent_routes.normalize_action_pacing('invalid') == ''


# ── Item 2: SSE & paired devices turn speed/pacing binding ───────────────


@pytest.mark.asyncio
async def test_sse_run_chat_action_binds_resets_and_forwards_speed_context(monkeypatch):
    from cognitrix.devices import turns as device_turns
    from cognitrix.sessions import groups as session_groups
    from cognitrix.sessions import resume as chat_resume
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.utils import sse as sse_mod

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(session_groups, 'reopen_for_new_message', noop)
    monkeypatch.setattr(chat_resume, 'track', lambda *a, **k: None)

    # 1. Local execution binds & resets turn_service_tier and turn_action_pacing (even on error).
    observed: list[tuple[str | None, str | None]] = []

    class FakeSession:
        def __init__(self, sid: str, *, fail: bool = False):
            self.id = sid
            self.agent_id = 'agent-1'
            self.user_id = 'user-1'
            self.chat: list = []
            self.incognito = False
            self.computer = None
            self.pending_messages = None
            self.last_turn_error = None
            self._fail = fail

        async def __call__(self, *_a, **_k):
            observed.append((turn_service_tier.get(), turn_action_pacing.get()))
            if self._fail:
                raise RuntimeError('turn exploded')

    agent = SimpleNamespace(id='agent-1', name='SpeedAgent', llm=None)
    mgr = sse_mod.SSEManager(agent)
    mgr.user_key = 'user-1'
    mgr.stream_id = 'stream-1'

    monkeypatch.setattr(device_turns, 'runs_elsewhere', lambda _s: None)
    monkeypatch.setattr(device_turns, 'held_elsewhere', lambda _s: None)
    monkeypatch.setattr(sse_mod, 'load_turn_document_capabilities', lambda *_a, **_k: asyncio.sleep(0, result=()))

    s_ok = FakeSession('sess-sse-1')
    monkeypatch.setattr(mgr, '_resolve_session', lambda *_a, **_k: asyncio.sleep(0, result=s_ok))
    await mgr._process_chat_action(
        {
            'session_id': 'sess-sse-1',
            'content': 'hello',
            'service_tier': ' ULTRAFAST ',
            'action_pacing': ' FAST ',
        },
        asyncio.Queue(),
        asyncio.Event(),
    )
    assert observed[-1] == ('ultrafast', 'fast')
    assert turn_service_tier.get() is None
    assert turn_action_pacing.get() is None

    # Invalid / omitted values bind None so app_settings defaults stay effective.
    s_default = FakeSession('sess-sse-default')
    monkeypatch.setattr(mgr, '_resolve_session', lambda *_a, **_k: asyncio.sleep(0, result=s_default))
    await mgr._process_chat_action(
        {'session_id': 'sess-sse-default', 'content': 'hi', 'service_tier': 'bogus', 'action_pacing': ''},
        asyncio.Queue(),
        asyncio.Event(),
    )
    assert observed[-1] == (None, None)
    assert turn_service_tier.get() is None
    assert turn_action_pacing.get() is None

    # Failure mid-turn still resets both ContextVars cleanly.
    s_fail = FakeSession('sess-sse-fail', fail=True)
    monkeypatch.setattr(mgr, '_resolve_session', lambda *_a, **_k: asyncio.sleep(0, result=s_fail))
    await mgr._process_chat_action(
        {'session_id': 'sess-sse-fail', 'content': 'boom', 'service_tier': 'fast', 'action_pacing': 'deliberate'},
        asyncio.Queue(),
        asyncio.Event(),
    )
    assert observed[-1] == ('fast', 'deliberate')
    assert turn_service_tier.get() is None
    assert turn_action_pacing.get() is None

    # 2. Remote forwarding includes service_tier and action_pacing in options.
    forwarded: list[dict] = []

    async def fake_forward(device, session, text, emit_fn, options, **kwargs):
        forwarded.append({'device': device, 'text': text, 'options': dict(options)})
        return {'type': 'turn_complete', 'content': 'remote ok', 'session_id': session.id}

    monkeypatch.setattr(device_turns, 'runs_elsewhere', lambda _s: 'peer-device-1')
    monkeypatch.setattr(device_turns, 'forward', fake_forward)

    s_remote = FakeSession('sess-sse-remote')
    monkeypatch.setattr(mgr, '_resolve_session', lambda *_a, **_k: asyncio.sleep(0, result=s_remote))
    await mgr._process_chat_action(
        {
            'session_id': 'sess-sse-remote',
            'content': 'run on peer',
            'service_tier': 'fast',
            'action_pacing': 'deliberate',
        },
        asyncio.Queue(),
        asyncio.Event(),
    )
    assert len(forwarded) == 1
    assert forwarded[0]['device'] == 'peer-device-1'
    assert forwarded[0]['options']['service_tier'] == 'fast'
    assert forwarded[0]['options']['action_pacing'] == 'deliberate'
    # Clean up any tracked runs.
    for sid in ('sess-sse-1', 'sess-sse-default', 'sess-sse-fail', 'sess-sse-remote'):
        chat_runs._RUNS.pop(('user-1', sid), None)


@pytest.mark.asyncio
async def test_devices_turns_chat_turn_binds_service_tier_and_action_pacing(monkeypatch):
    from cognitrix.devices import turns as device_turns

    fake_svc = SimpleNamespace(
        engine=SimpleNamespace(owner='owner-1', agent_id=lambda _a: 'agent-1'),
        home=SimpleNamespace(identity=lambda: SimpleNamespace(id='dev-1', name='Workstation')),
    )
    fake_session = SimpleNamespace(
        id='sess-dev-1',
        agent_id='agent-1',
        user_id='owner-1',
        chat=[],
        computer=None,
    )
    fake_agent = SimpleNamespace(id='agent-1', name='Worker', llm=None)

    async def fake_session_get(_sid):
        return fake_session

    async def fake_require_owned(*_a, **_k):
        return None

    async def fake_find_agent(*_a, **_k):
        return fake_agent

    captured_setups: list = []

    class FakeRun:
        running = False
        status = 'complete'
        events = [{'type': 'turn_complete', 'content': 'done'}]
        stop = None

        async def follow(self):
            yield self.events[-1]

    def fake_run_in_bg(*_a, setup=None, **_k):
        captured_setups.append(setup)
        return FakeRun()

    monkeypatch.setattr(device_turns, 'sync', lambda: fake_svc)
    monkeypatch.setattr(device_turns, 'can_run_on_device', lambda _s: True)
    monkeypatch.setattr('cognitrix.sessions.base.Session.get', fake_session_get)
    monkeypatch.setattr('cognitrix.session_ownership.require_active_owned', fake_require_owned)
    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', fake_find_agent)
    monkeypatch.setattr('cognitrix.sessions.agent_chats.run_in_background', fake_run_in_bg)

    async def send(_ev):
        return None

    rev = device_turns._history_revision(fake_session)
    await device_turns._chat_turn(
        'peer-a',
        {
            'session_id': 'sess-dev-1',
            'agent_id': 'agent-1',
            'history_revision': rev,
            'text': 'hello',
            'attended': True,
            'caller_limit': '',
            'service_tier': ' FAST ',
            'action_pacing': ' Deliberate ',
        },
        send,
    )
    assert len(captured_setups) == 1

    # Run setup() in an isolated Context so we observe what the background task sees.
    ctx = contextvars.copy_context()

    def _run_setup():
        captured_setups[0]()
        return turn_service_tier.get(), turn_action_pacing.get()

    assert ctx.run(_run_setup) == ('fast', 'deliberate')

    # Invalid values leave ContextVars at None.
    captured_setups.clear()
    await device_turns._chat_turn(
        'peer-a',
        {
            'session_id': 'sess-dev-1',
            'agent_id': 'agent-1',
            'history_revision': rev,
            'text': 'hello',
            'attended': True,
            'caller_limit': '',
            'service_tier': 'warp',
            'action_pacing': 'ludicrous',
        },
        send,
    )
    ctx2 = contextvars.copy_context()
    assert ctx2.run(lambda: (captured_setups[0](), turn_service_tier.get(), turn_action_pacing.get())[1:]) == (
        None,
        None,
    )


# ── Item 3: Speculative lookup consumption in memory & knowledge tools ───


@pytest.mark.asyncio
async def test_memory_search_consumes_speculative_cache_and_falls_back(monkeypatch):
    row_spec = SimpleNamespace(id='m-spec-1234', content='Prefers Postgres 17', scope='global', valid_until='')
    row_live = SimpleNamespace(id='m-live-5678', content='Lives in Lisbon', scope='global', valid_until='')

    monkeypatch.setattr(memory_saved, 'get_settings', lambda _u: asyncio.sleep(0, result=SimpleNamespace(enabled=True)))
    live_calls: list[str] = []

    async def fake_live_search(uid, parent, query):
        live_calls.append(query)
        return [row_live]

    monkeypatch.setattr(memory_saved, 'search', fake_live_search)
    tok_ctx = set_execution_context(ToolExecutionContext(user_id='u1', session_id=None))
    cache = SpeculativeLookupCache()
    cache.start(KIND_MEMORY, 'preferred postgres database version', lambda: asyncio.sleep(0, result=[row_spec]))
    cache.start(KIND_MEMORY, 'empty speculative result check', lambda: asyncio.sleep(0, result=[]))
    tok_cache = active_speculative_cache.set(cache)
    try:
        # 1. Hit from speculative cache -> does NOT call saved.search.
        res_hit = await memory_tool.run(action='search', query='preferred postgres database version')
        assert 'Prefers Postgres 17' in res_hit.content
        assert live_calls == []

        # 2. Empty list hit from speculative cache -> used directly, does NOT call saved.search.
        res_empty = await memory_tool.run(action='search', query='empty speculative result check')
        assert 'No saved memories match' in res_empty.content
        assert live_calls == []

        # 3. Miss -> falls back to saved.search.
        res_miss = await memory_tool.run(action='search', query='where do I live right now')
        assert 'Lives in Lisbon' in res_miss.content
        assert live_calls == ['where do I live right now']
    finally:
        await cache.cancel_all()
        active_speculative_cache.reset(tok_cache)
        reset_execution_context(tok_ctx)


@pytest.mark.asyncio
async def test_search_knowledge_consumes_speculative_cache_slices_and_falls_back(monkeypatch):
    from cognitrix import knowledge as knowledge_mod

    spec_hits = [
        {'name': f'Doc {i}', 'collection': 'Handbook', 'position': i, 'text': f'Passage {i}'}
        for i in range(4)
    ]
    live_hits = [{'name': 'Live Doc', 'collection': 'Handbook', 'position': 0, 'text': 'Live passage'}]
    live_calls: list[tuple] = []

    async def fake_kb_search(owner, cols, query, limit):
        live_calls.append((owner, list(cols), query, limit))
        return live_hits

    monkeypatch.setattr(knowledge_mod, 'search', fake_kb_search)
    parent = SimpleNamespace(knowledge=['col-1'], owner_id='u1')

    cache = SpeculativeLookupCache()
    cache.start(KIND_KNOWLEDGE, 'onboarding vacation pto policy', lambda: asyncio.sleep(0, result=spec_hits))
    tok_cache = active_speculative_cache.set(cache)
    try:
        # 1. Hit sliced to limit=2, formatted identically, without calling knowledge.search.
        res_hit = await knowledge_tools.search_knowledge.run(
            query='onboarding vacation pto policy', limit=2, parent=parent
        )
        assert '[1] Doc 0 (collection: Handbook, part 1)\nPassage 0' in res_hit.content
        assert '[2] Doc 1 (collection: Handbook, part 2)\nPassage 1' in res_hit.content
        assert '[3] Doc 2' not in res_hit.content
        assert live_calls == []

        # 2. Miss falls back to knowledge.search.
        res_miss = await knowledge_tools.search_knowledge.run(
            query='completely different finance query', limit=3, parent=parent
        )
        assert '[1] Live Doc (collection: Handbook, part 1)\nLive passage' in res_miss.content
        assert live_calls == [('u1', ['col-1'], 'completely different finance query', 3)]
    finally:
        await cache.cancel_all()
        active_speculative_cache.reset(tok_cache)


# ── Item 4: Tool registration & safety classification ────────────────────


def test_wave1_tools_registered_and_classified(monkeypatch):
    import cognitrix.tools as tools_pkg

    clear_tool_cache()
    assert 'run_action_plan' in tools_pkg.__all__
    assert 'show_on_screen' in tools_pkg.__all__
    assert ToolManager.get_by_name('run_action_plan') is not None
    assert ToolManager.get_by_name('show_on_screen') is not None
    assert {'run_action_plan', 'show_on_screen', 'do_in_window'} <= _DESKTOP_TOOL_NAMES

    assert 'show_on_screen' in _KNOWN_LOW
    assert {'run_action_plan', 'do_in_window'} <= _DESKTOP_CONTROL
    assert {'run_action_plan', 'do_in_window'} <= _SANDBOX_WINDOW_TOOLS

    detector = DestructiveOpDetector()
    # show_on_screen is always low risk (overlay drawing only).
    monkeypatch.setattr('cognitrix.safety.destructive_ops._sandboxed_computer', lambda: False)
    assert detector.analyze('show_on_screen', {'kind': 'highlight', 'x': 10, 'y': 20}).risk_level is RiskLevel.LOW

    # run_action_plan & do_in_window: MEDIUM on person's computer, LOW in sandboxed computer.
    for tool_name in ('run_action_plan', 'do_in_window'):
        res_host = detector.analyze(tool_name, {'window_id': 1})
        assert res_host.risk_level is RiskLevel.MEDIUM and 'desktop_control' in res_host.categories

    monkeypatch.setattr('cognitrix.safety.destructive_ops._sandboxed_computer', lambda: True)
    for tool_name in ('run_action_plan', 'do_in_window'):
        res_box = detector.analyze(tool_name, {'window_id': 1})
        assert res_box.risk_level is RiskLevel.LOW and 'sandbox_computer' in res_box.categories
        res_person = detector.analyze(tool_name, {'window_id': 1, 'computer': 'person'})
        assert res_person.risk_level is RiskLevel.MEDIUM and 'desktop_control' in res_person.categories


# ── Item 5: Fast tiered safety gate wiring in tools/computer.py ──────────


def _safety_driver():
    backend = ObserveFakeBackend()
    backend.windows[10] = WindowInfo(10, 'Inbox - Mail', 'chromium', 20, rect=(0, 0, 800, 600), kind='chromium')
    backend.trees[10] = [
        Element('entry', 'Search', value='', actions=['set_value'], rect=(20, 20, 300, 50)),
        Element('Button', 'Pay $49.00', actions=['invoke'], rect=(20, 80, 180, 120)),
        Element('Button', 'Send Email', actions=['invoke'], rect=(20, 140, 180, 180)),
        Element('Button', 'Delete', actions=['invoke'], rect=(20, 200, 180, 240)),
        Element('password text', 'Password', value='', actions=['set_value'], rect=(20, 260, 260, 290)),
    ]
    backend.windows[11] = WindowInfo(11, 'Bitwarden - Vault', 'bitwarden', 21, rect=(0, 0, 800, 600))
    backend.trees[11] = [
        Element('Button', 'Next', actions=['invoke'], rect=(20, 20, 120, 50)),
    ]
    driver = Driver(backend)
    driver.settle_s = 0
    driver.look(10)
    driver.look(11)
    return driver, backend


@pytest.mark.asyncio
async def test_computer_tools_benign_actions_skip_gate_action(monkeypatch):
    driver, _ = _safety_driver()
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])

    async def forbidden_gate(*_a, **_k):
        raise AssertionError('gate_action must not be called for benign actions')

    monkeypatch.setattr(safety, 'gate_action', forbidden_gate)

    r_set = await computer_tools.set_text.run(window_id=10, text='notebooks', element=0, observe=False)
    assert r_set.outcome is not None and r_set.outcome.status == 'success'

    r_key = await computer_tools.press_key_in_window.run(window_id=10, keys='tab', observe=False)
    assert r_key.outcome is not None and r_key.outcome.status == 'success'

    r_plan = await computer_tools.run_action_plan.run(
        window_id=10,
        steps=[{'action': 'set_text', 'element': 0, 'text': 'pens'}],
    )
    assert r_plan.outcome is not None and r_plan.outcome.status == 'success'


@pytest.mark.asyncio
async def test_computer_tools_safety_gate_block_escalate_and_countdown(monkeypatch):
    driver, backend = _safety_driver()
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])

    clicked: list[str] = []
    backend.effects[(10, 'post_click')] = lambda: clicked.append('post_click')
    backend.effects[(10, 'Pay $49.00')] = lambda: clicked.append('pay')
    backend.effects[(10, 'Send Email')] = lambda: clicked.append('send')
    backend.effects[(10, 'Delete')] = lambda: clicked.append('delete')

    # 1. Block: raw text into password field & password manager window.
    r_pw = await computer_tools.set_text.run(window_id=10, text='my-raw-password', element=4)
    assert r_pw.outcome is not None and r_pw.outcome.status == 'error'
    assert r_pw.outcome.error is not None and r_pw.outcome.error.code == 'safety_blocked'
    assert backend.trees[10][4].value == ''

    r_pm = await computer_tools.click_element.run(window_id=11, element=0)
    assert r_pm.outcome is not None and r_pm.outcome.error is not None
    assert r_pm.outcome.error.code == 'safety_blocked'

    # 2. Escalate: payment button (click_element + click_in_window) and shift+delete (press_key_in_window).
    r_pay = await computer_tools.click_element.run(window_id=10, element=1)
    assert r_pay.outcome is not None and r_pay.outcome.error is not None
    assert r_pay.outcome.error.code == 'safety_escalated'

    r_pay_pt = await computer_tools.click_in_window.run(window_id=10, x=80, y=100)
    assert r_pay_pt.outcome is not None and r_pay_pt.outcome.error is not None
    assert r_pay_pt.outcome.error.code == 'safety_escalated'

    r_shift_del = await computer_tools.press_key_in_window.run(window_id=10, keys='shift+delete')
    assert r_shift_del.outcome is not None and r_shift_del.outcome.error is not None
    assert r_shift_del.outcome.error.code == 'safety_escalated'
    assert clicked == []

    # 3. Countdown cancelled by overlay.cancel_countdown -> safety_cancelled, no execution.
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue = overlay.hub.subscribe()
    try:
        task = asyncio.create_task(computer_tools.click_element.run(window_id=10, element=2, observe=False))
        ev = await asyncio.wait_for(queue.get(), timeout=2.0)
        assert ev['kind'] == 'countdown'
        overlay.cancel_countdown(ev['countdown_id'])
        r_cancel = await asyncio.wait_for(task, timeout=2.0)
    finally:
        overlay.hub.unsubscribe(queue)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert r_cancel.outcome is not None and r_cancel.outcome.error is not None
    assert r_cancel.outcome.error.code == 'safety_cancelled'
    assert clicked == []

    # 4. Countdown cancelled by mouse takeover -> safety_cancelled, no execution.
    cursor = [(100, 100)]
    monkeypatch.setattr(backend, 'cursor_pos', lambda: cursor[0])
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue2 = overlay.hub.subscribe()
    try:
        task2 = asyncio.create_task(computer_tools.click_element.run(window_id=10, element=3, observe=False))
        ev2 = await asyncio.wait_for(queue2.get(), timeout=2.0)
        assert ev2['kind'] == 'countdown'
        cursor[0] = (200, 100)  # >= 24px movement triggers MouseTakeoverDetector
        r_takeover = await asyncio.wait_for(task2, timeout=2.0)
    finally:
        overlay.hub.unsubscribe(queue2)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert r_takeover.outcome is not None and r_takeover.outcome.error is not None
    assert r_takeover.outcome.error.code == 'safety_cancelled'
    assert clicked == []

    # 5. Undisturbed short countdown completes and executes the click.
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '0.03')
    try:
        r_sent = await computer_tools.click_element.run(window_id=10, element=2, observe=False)
    finally:
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)
    assert r_sent.outcome is not None and r_sent.outcome.status == 'success'
    assert clicked == ['post_click']


@pytest.mark.asyncio
async def test_run_action_plan_safety_gate_stops_on_escalate_block_and_cancel(monkeypatch):
    driver, backend = _safety_driver()
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='agent': driver)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])

    # Step 1 (Search) runs, Step 2 (Pay $49.00) escalates and stops before clicking.
    r_esc = await computer_tools.run_action_plan.run(
        window_id=10,
        steps=[
            {'action': 'set_text', 'element': 0, 'text': 'step1-ok'},
            {'action': 'click', 'element': 1},
        ],
    )
    assert r_esc.outcome is not None and r_esc.outcome.status == 'error'
    assert r_esc.outcome.error is not None and r_esc.outcome.error.code == 'safety_escalated'
    assert backend.trees[10][0].value == 'step1-ok'
    assert backend.posted == []

    # Step 1 blocks raw token typing -> safety_blocked.
    r_blk = await computer_tools.run_action_plan.run(
        window_id=10,
        steps=[{'action': 'set_text', 'element': 0, 'text': 'ghp_1234567890abcdefghij123456'}],
    )
    assert r_blk.outcome is not None and r_blk.outcome.error is not None
    assert r_blk.outcome.error.code == 'safety_blocked'
    assert backend.trees[10][0].value == 'step1-ok'

    # Step 1 countdown cancelled -> safety_cancelled.
    app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', '5')
    queue = overlay.hub.subscribe()
    try:
        task = asyncio.create_task(
            computer_tools.run_action_plan.run(
                window_id=10,
                steps=[{'action': 'click', 'element': 2}],
            )
        )
        ev = await asyncio.wait_for(queue.get(), timeout=2.0)
        assert ev['kind'] == 'countdown'
        overlay.cancel_countdown(ev['countdown_id'])
        r_can = await asyncio.wait_for(task, timeout=2.0)
    finally:
        overlay.hub.unsubscribe(queue)
        app_settings.override('COGNITRIX_SAFETY_COUNTDOWN_S', None)

    assert r_can.outcome is not None and r_can.outcome.error is not None
    assert r_can.outcome.error.code == 'safety_cancelled'
    assert backend.posted == []


# ── Item 6: Sandbox RPC forwarding & backward compatibility ──────────────


def test_sandbox_result_serialization_round_trip_and_legacy_compat():
    el = Element('Button', 'Confirm', value=None, actions=['invoke'], rect=(10, 20, 90, 50), state={'focused': True})
    full = ActionResult(
        CONFIRMED,
        'Clicked.',
        focus_changed=True,
        diff_text="+ [0] Button 'Confirm'",
        image_b64='YWJj',
        image_mime='image/png',
        settled_ms=42.5,
        snapshot_id='s9',
        elements_after=[el],
    )
    wire = result_to_dict(full)
    restored = result_from_dict(wire)
    assert restored.status == CONFIRMED
    assert restored.message == 'Clicked.'
    assert restored.focus_changed is True
    assert restored.diff_text == "+ [0] Button 'Confirm'"
    assert restored.image_b64 == 'YWJj'
    assert restored.image_mime == 'image/png'
    assert restored.settled_ms == pytest.approx(42.5)
    assert restored.snapshot_id == 's9'
    assert restored.elements_after is not None and len(restored.elements_after) == 1
    assert restored.elements_after[0].name == 'Confirm'
    assert restored.elements_after[0].state == {'focused': True}

    # Empty elements_after (window closed) preserves [] rather than None.
    closed = result_from_dict(result_to_dict(ActionResult(CONFIRMED, 'Closed', diff_text='Window closed.', elements_after=[])))
    assert closed.elements_after == []

    # Legacy payload from older sandbox images omits new keys.
    legacy = result_from_dict({'status': CONFIRMED, 'message': 'ok', 'focus_changed': False})
    assert legacy == ActionResult(CONFIRMED, 'ok', False)


def test_remote_driver_forwards_observe_and_pacing_and_degrades_on_old_workers():
    backend = ObserveFakeBackend()
    sandboxed = Driver(backend, sandbox=True)
    sandboxed.settle_s = 0
    worker = Worker(sandboxed)
    recorded_calls: list[tuple[str, dict]] = []

    class RecordingBox:
        def request(self, method, path, body=None, timeout=None):
            recorded_calls.append((body['method'], dict(body.get('args') or {})))
            return worker.call(body['method'], body.get('args') or {}, body.get('actor'))

        def desktop(self, name):
            return {'name': name}

    remote = RemoteDriver(RecordingBox(), 'agent-x')
    remote.look(1, viewer='v1')
    backend.effects[(1, 'Open Modal')] = lambda: backend.trees[1].append(
        Element('Button', 'Confirm', actions=['invoke'], rect=(50, 200, 170, 240))
    )
    backend.effects[(1, 'Confirm')] = lambda: setattr(backend.trees[1][1], 'name', 'Status: confirmed')

    # Forward explicit observe=True and pacing=FAST (serialized as 'fast' string).
    res = remote.act_on_element(1, 0, viewer='v1', observe=True, pacing=FAST)
    assert res.status == CONFIRMED
    assert "+ [3] Button 'Confirm'" in res.diff_text
    assert res.image_b64 is not None and res.image_mime == 'image/jpeg'
    assert res.snapshot_id is not None
    assert res.elements_after is not None and len(res.elements_after) == 4
    assert recorded_calls[-1][0] == 'act_on_element'
    assert recorded_calls[-1][1]['observe'] is True
    assert recorded_calls[-1][1]['pacing'] == 'fast'

    # RemoteDriver synced _snapshots & _seen -> can act immediately on [3] without another look()!
    tok = turn_action_pacing.set('deliberate')
    try:
        res2 = remote.act_on_element(1, 3, viewer='v1', observe=True)
    finally:
        turn_action_pacing.reset(tok)
    assert res2.status == CONFIRMED
    assert 'Status: confirmed' in res2.diff_text
    assert recorded_calls[-1][1]['pacing'] == 'deliberate'

    # Forward observe/pacing on set_text, click_point, type_text, press_key, scroll.
    remote.look(2, viewer='v1')
    backend.effects[(2, 'post_click')] = lambda: backend.trees[2].append(Element('Text', 'Clicked'))
    backend.effects[(2, 'scroll')] = lambda: backend.trees[2].append(Element('Text', 'Scrolled'))
    r_set = remote.set_text(2, 'hi', 0, viewer='v1', observe=True, pacing='fast')
    assert r_set.image_b64 is not None and recorded_calls[-1][1]['observe'] is True
    assert recorded_calls[-1][1]['pacing'] == 'fast'

    r_click = remote.click_point(2, 100, 100, viewer='v1', observe=True, pacing='balanced')
    assert r_click.snapshot_id is not None and recorded_calls[-1][1]['pacing'] == 'balanced'

    r_type = remote.type_text(2, '!', viewer='v1', observe=True, pacing='fast')
    assert r_type.snapshot_id is not None and recorded_calls[-1][1]['observe'] is True

    r_key = remote.press_key(2, 'ctrl+s', viewer='v1', observe=True, pacing='deliberate')
    assert r_key.snapshot_id is not None and recorded_calls[-1][1]['viewer'] == 'v1'
    assert recorded_calls[-1][1]['pacing'] == 'deliberate'

    r_scroll = remote.scroll(2, 'down', 2, viewer='v1', observe=True, pacing='fast')
    assert r_scroll.snapshot_id is not None and recorded_calls[-1][1]['observe'] is True

    # Older sandbox worker that rejects observe/pacing kwargs degrades gracefully.
    legacy_calls: list[dict] = []

    class LegacyBox:
        def request(self, method, path, body=None, timeout=None):
            args = dict(body.get('args') or {})
            legacy_calls.append(args)
            if 'observe' in args or 'pacing' in args:
                return {'ok': False, 'error': 'bad_args', 'message': "got an unexpected keyword argument 'observe'"}
            return {'ok': True, 'result': {'status': CONFIRMED, 'message': 'legacy ok', 'focus_changed': False}}

        def desktop(self, name):
            return {'name': name}

    legacy_remote = RemoteDriver(LegacyBox(), 'agent-old')
    legacy_res = legacy_remote.act_on_element(1, 0, observe=True, pacing='fast')
    assert legacy_res.status == CONFIRMED and legacy_res.message == 'legacy ok'
    assert len(legacy_calls) == 2
    assert 'observe' in legacy_calls[0] and 'observe' not in legacy_calls[1]


def test_sandbox_modules_import_only_stdlib_and_computer():
    stdlib = sys.stdlib_module_names
    for rel in ('cognitrix/computer/sandbox/__init__.py', 'cognitrix/computer/sandbox/worker.py'):
        tree = ast.parse((ROOT / rel).read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split('.')[0]
                    assert top in stdlib or alias.name.startswith('cognitrix.computer') or top == 'PIL', (rel, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split('.')[0]
                assert top in stdlib or node.module.startswith('cognitrix.computer') or top == 'PIL', (rel, node.module)


# ── Item 7: COGNITRIX_SCREEN_STREAM_FPS & Tauri overlay capabilities ────


def test_screen_stream_fps_setting_and_tauri_overlay_cancel_capability(monkeypatch, tmp_path):
    monkeypatch.setattr(app_settings, 'settings_file', lambda: tmp_path / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_env_fallback', False)
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(app_settings, '_overrides', {})

    spec = app_settings.registry()['COGNITRIX_SCREEN_STREAM_FPS']
    assert spec.page == 'advanced'
    assert spec.group == 'Speed and computer use'
    assert spec.default == '5'
    assert spec.kind == 'number'

    assert screen_stream.configured_fps() == pytest.approx(5.0)
    app_settings.set_many({'COGNITRIX_SCREEN_STREAM_FPS': '8.5'})
    assert screen_stream.configured_fps() == pytest.approx(8.5)

    build_rs = (ROOT / 'desktop/src-tauri/build.rs').read_text(encoding='utf-8')
    assert '"overlay_cancel_countdown"' in build_rs

    overlay_cap = json.loads((ROOT / 'desktop/src-tauri/capabilities/overlay.json').read_text(encoding='utf-8'))
    assert 'allow-overlay-cancel-countdown' in overlay_cap['permissions']


# ── Slice 2 audit regressions: H14, M1, M7 ──────────────────────────────


@pytest.mark.asyncio
async def test_h14_real_session_propagates_service_tier_through_sse_and_team_chat(monkeypatch):
    from cognitrix.api.routes import team_chat as team_chat_routes
    from cognitrix.devices import turns as device_turns
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.sessions import groups as session_groups
    from cognitrix.sessions import resume as chat_resume
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session
    from cognitrix.teams.base import Team
    from cognitrix.utils import sse as sse_mod
    from cognitrix.utils.llm_response import LLMResponse

    async def noop(*_a, **_k):
        return None

    async def fake_build_prompt(self, agent, session):
        return [
            {'role': 'system', 'type': 'text', 'content': 'SYS'},
            {'role': 'User', 'type': 'text', 'content': 'hello'},
        ]

    monkeypatch.setattr('cognitrix.memory.hybrid_context.HybridContextManager.build_prompt', fake_build_prompt)
    monkeypatch.setattr(Session, 'set_ran_on', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_save_default_folders', noop)
    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_turn_sandbox', lambda self, a, i, ctx=None: False)
    monkeypatch.setattr('cognitrix.file_changes.turns.start', noop)
    monkeypatch.setattr('cognitrix.providers.harness._wait_exited', noop)
    monkeypatch.setattr('cognitrix.tools.code_mode.turn_tools', lambda _a: [])
    monkeypatch.setattr('cognitrix.computer.sandbox.client.sandbox_mode', lambda: '')
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)
    monkeypatch.setattr(session_groups, 'reopen_for_new_message', noop)
    monkeypatch.setattr(chat_resume, 'track', lambda *a, **k: None)
    monkeypatch.setattr(device_turns, 'runs_elsewhere', lambda _s: None)
    monkeypatch.setattr(device_turns, 'held_elsewhere', lambda _s: None)
    monkeypatch.setattr(sse_mod, 'load_turn_document_capabilities', lambda *_a, **_k: asyncio.sleep(0, result=()))

    llm = LLM(provider='openai', base_url='http://example.invalid/v1', api_key='sk-test', model='gpt-4.1')
    agent = Agent(id='agent-h14', name='SpeedBot', llm=llm, system_prompt='sys', tools=[], owner_id='u-h14')

    async def fake_generate(_llm, prompt, stream=False, tools=None, **kw):
        resp = LLMResponse()
        resp.add_chunk('Fast answer!')
        resp.timing = {'open_ms': 8, 'first_event_ms': 14, 'ttft_ms': 18, 'stream_ms': 35, 'service_tier': 'priority'}
        if stream:
            async def _gen():
                yield resp
            return _gen()
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    # 1. Real Session via SSEManager -> turn_timing, reply_saved, session attrs, and turn_complete all have service_tier.
    sess = Session(id='sess-h14-sse', agent_id='agent-h14', user_id='u-h14')
    mgr = sse_mod.SSEManager(agent)
    mgr.user_key = 'u-h14'
    mgr.stream_id = 'stream-h14'
    monkeypatch.setattr(mgr, '_resolve_session', lambda *_a, **_k: asyncio.sleep(0, result=sess))

    q: asyncio.Queue = asyncio.Queue()
    done_ev = asyncio.Event()
    mgr.turn_output_queue = q
    mgr.turn_terminal_event = done_ev
    task = asyncio.create_task(
        mgr._process_chat_action(
            {'session_id': 'sess-h14-sse', 'content': 'hello', 'service_tier': 'fast'},
            q,
            done_ev,
        )
    )
    mgr.active_task = task
    await task
    emitted: list[dict] = []
    while not q.empty():
        emitted.append(q.get_nowait())

    assert sess.last_service_tier == 'priority'
    assert isinstance(sess.last_timing, dict) and sess.last_timing.get('service_tier') == 'priority'
    timing_row = next(m for m in sess.chat if m.get('type') == 'turn_timing')
    assert timing_row['service_tier'] == 'priority'
    assert any(ev.get('type') == 'reply_saved' and ev.get('service_tier') == 'priority' for ev in emitted)
    assert done_ev.is_set()
    assert mgr.turn_terminal is not None
    assert mgr.turn_terminal.get('type') == 'turn_complete'
    assert mgr.turn_terminal.get('service_tier') == 'priority'
    sse_run = chat_runs.get_run('u-h14', 'sess-h14-sse')
    assert sse_run is not None
    assert any(ev.get('type') == 'turn_complete' and ev.get('service_tier') == 'priority' for ev in sse_run.events)
    chat_runs._RUNS.pop(('u-h14', 'sess-h14-sse'), None)

    # 2. Real team_chat._run_turn -> real group_chat.run_group_turn -> real Session (no mock on run_group_turn).
    team_sess = Session(
        id='sess-h14-team',
        team_id='team-h14',
        user_id='u-h14',
        group_chat=True,
        chat=[{'role': 'User', 'type': 'text', 'content': 'hi team', 'speaker_id': 'user', 'speaker': 'You'}],
    )
    team = Team(id='team-h14', name='SpeedTeam', description='Test', assigned_agents=['agent-h14'], leader_id='agent-h14')
    team_run = chat_runs.start_run('u-h14', 'team:team-h14', 'sess-h14-team', prompt='hi team', history_len=1)
    try:
        await team_chat_routes._run_turn(
            team_sess,
            team,
            [agent],
            'hi team',
            run=team_run,
            run_key='u-h14',
            effort=None,
            fast_mode=None,
            service_tier='fast',
            action_pacing=None,
        )
    finally:
        chat_runs._RUNS.pop(('u-h14', 'sess-h14-team'), None)

    assert any(ev.get('type') == 'reply_saved' and ev.get('service_tier') == 'priority' for ev in team_run.events)
    assert any(ev.get('type') == 'turn_complete' and ev.get('service_tier') == 'priority' for ev in team_run.events)
    assert any(m.get('type') == 'turn_timing' and m.get('service_tier') == 'priority' for m in team_sess.chat)


@pytest.mark.asyncio
async def test_m7_sse_resets_all_contextvars_on_mid_setup_exception(monkeypatch):
    from cognitrix.devices import turns as device_turns
    from cognitrix.media import context as media_ctx
    from cognitrix.providers.base import turn_fast_mode, turn_reasoning_effort
    from cognitrix.questions.broker import question_turn_ctx
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.sessions import groups as session_groups
    from cognitrix.sessions import resume as chat_resume
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.utils import sse as sse_mod

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(session_groups, 'reopen_for_new_message', noop)
    monkeypatch.setattr(chat_resume, 'track', lambda *a, **k: None)
    monkeypatch.setattr(device_turns, 'runs_elsewhere', lambda _s: None)
    monkeypatch.setattr(device_turns, 'held_elsewhere', lambda _s: None)
    monkeypatch.setattr(sse_mod, 'load_turn_document_capabilities', lambda *_a, **_k: asyncio.sleep(0, result=()))

    # Raise right after the first 7 ContextVars are .set(), before session() starts.
    def explode_media(_ctx):
        raise RuntimeError('media context setup failed')

    monkeypatch.setattr(media_ctx, 'set_media_turn_context', explode_media)

    fake_session = SimpleNamespace(
        id='sess-m7-err',
        agent_id='agent-m7',
        user_id='u-m7',
        chat=[],
        incognito=False,
        computer=None,
        pending_messages=None,
        last_turn_error=None,
    )
    agent = SimpleNamespace(id='agent-m7', name='Agent', llm=None)
    mgr = sse_mod.SSEManager(agent)
    mgr.user_key = 'u-m7'
    mgr.stream_id = 'stream-m7'
    monkeypatch.setattr(mgr, '_resolve_session', lambda *_a, **_k: asyncio.sleep(0, result=fake_session))

    try:
        await mgr._process_chat_action(
            {
                'session_id': 'sess-m7-err',
                'content': 'hello',
                'reasoning_effort': 'high',
                'fast_mode': True,
                'service_tier': 'fast',
                'action_pacing': 'fast',
                'timezone': 'UTC',
            },
            asyncio.Queue(),
            asyncio.Event(),
        )
    finally:
        chat_runs._RUNS.pop(('u-m7', 'sess-m7-err'), None)

    # Every ContextVar bound before the exception must be cleanly reset.
    assert web_turn_ctx.get() is None
    assert question_turn_ctx.get() is None
    assert turn_reasoning_effort.get() is None
    assert turn_fast_mode.get() is None
    assert turn_service_tier.get() is None
    assert turn_action_pacing.get() is None
    assert chat_runs.current_run.get() is None


@pytest.mark.asyncio
async def test_m1_session_wires_predicted_output_on_no_tool_turns_and_falls_back(monkeypatch):
    from cognitrix.models import Agent
    from cognitrix.models.tool import Tool
    from cognitrix.providers import prediction
    from cognitrix.providers.base import LLM
    from cognitrix.sessions.base import Session
    from cognitrix.utils.llm_response import LLMResponse

    async def noop(*_a, **_k):
        return None

    async def fake_build_prompt(self, agent, session):
        return [
            {'role': 'system', 'type': 'text', 'content': 'SYS'},
            {'role': 'User', 'type': 'text', 'content': 'Rewrite this file:\n```python\nprint(1)\n```'},
        ]

    monkeypatch.setattr('cognitrix.memory.hybrid_context.HybridContextManager.build_prompt', fake_build_prompt)
    monkeypatch.setattr(Session, 'set_ran_on', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_save_default_folders', noop)
    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_turn_sandbox', lambda self, a, i, ctx=None: False)
    monkeypatch.setattr('cognitrix.file_changes.turns.start', noop)
    monkeypatch.setattr('cognitrix.providers.harness._wait_exited', noop)
    monkeypatch.setattr('cognitrix.tools.code_mode.turn_tools', lambda _a: [])
    monkeypatch.setattr('cognitrix.computer.sandbox.client.sandbox_mode', lambda: '')
    monkeypatch.setattr('cognitrix.sessions.titles.schedule', lambda *a, **k: None)

    seen_predictions: list[str | None] = []

    async def fake_generate(_llm, prompt, stream=False, tools=None, **kw):
        seen_predictions.append(prediction.turn_prediction_content.get())
        resp = LLMResponse()
        resp.add_chunk('print(2)')
        return resp

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    # 1. Graceful fallback when extract_rewrite_source is not present on prediction module.
    monkeypatch.delattr(prediction, 'extract_rewrite_source', raising=False)
    no_tool_llm = LLM(
        provider='openai',
        base_url='https://api.openai.com/v1',
        api_key='sk-test',
        model='gpt-4.1',
        supports_tool_use=False,
    )
    no_tool_agent = Agent(id='a-m1-no-tools', name='Rewriter', llm=no_tool_llm, system_prompt='sys', tools=[])
    s1 = Session(id='sess-m1-fallback', agent_id='a-m1-no-tools')
    await s1('Rewrite this file', no_tool_agent, interface='cli', stream=False, output=lambda *a, **k: None)
    assert seen_predictions == [None]
    assert prediction.turn_prediction_content.get() is None

    # 2. When extract_rewrite_source is present: bound on no-tool turns, skipped on tool turns.
    extractor_calls: list[Any] = []

    def fake_extract(messages, *, prior_reply=None):
        extractor_calls.append(messages)
        if isinstance(messages, list) and messages and messages[-1].get('role') == 'user':
            return 'print(1)\n'
        return None

    monkeypatch.setattr(prediction, 'extract_rewrite_source', fake_extract, raising=False)

    seen_predictions.clear()
    s2 = Session(id='sess-m1-active', agent_id='a-m1-no-tools')
    await s2('Rewrite this file', no_tool_agent, interface='cli', stream=False, output=lambda *a, **k: None)
    assert seen_predictions == ['print(1)\n']
    assert len(extractor_calls) == 1
    assert prediction.turn_prediction_content.get() is None

    # Tool-enabled turn must NOT invoke extract_rewrite_source or bind prediction.
    tool_llm = LLM(
        provider='openai',
        base_url='https://api.openai.com/v1',
        api_key='sk-test',
        model='gpt-4.1',
        supports_tool_use=True,
    )
    tool_agent = Agent(
        id='a-m1-tools',
        name='ToolAgent',
        llm=tool_llm,
        system_prompt='sys',
        tools=[Tool(name='Ping', description='Ping', parameters={})],
    )
    seen_predictions.clear()
    extractor_calls.clear()
    s3 = Session(id='sess-m1-tools', agent_id='a-m1-tools')
    await s3('Rewrite this file', tool_agent, interface='cli', stream=False, output=lambda *a, **k: None)
    assert seen_predictions == [None]
    assert extractor_calls == []
    assert prediction.turn_prediction_content.get() is None
