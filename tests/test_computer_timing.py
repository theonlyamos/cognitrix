"""Per-action timing of computer use (cognitrix/computer/timing.py), through
the real tool wrapper with a fake driver."""
import asyncio
import logging
import time
import types

import pytest

from cognitrix.computer import CONFIRMED, ActionResult
from cognitrix.computer import timing
from cognitrix.tools import computer as tools
from cognitrix.tools.resilient_tool_wrapper import ResilientToolManager
from cognitrix.tools.utils import ToolExecutionContext, set_execution_context


class FakeDriver:
    """Just enough driver for press_key_in_window and scroll_window."""

    def __init__(self, delay: float = 0.02):
        self.delay = delay
        self.calls = []

    def press_key(self, window_id, keys, use_screen=False):
        time.sleep(self.delay)
        self.calls.append(('key', window_id, keys))
        return ActionResult(CONFIRMED, f'Pressed {keys}.')

    def scroll(self, window_id, direction, amount, element=None, viewer=None):
        time.sleep(self.delay)
        self.calls.append(('scroll', window_id, direction))
        return ActionResult(CONFIRMED, f'Scrolled {direction}.')


@pytest.fixture
def driver(monkeypatch):
    fake = FakeDriver()
    monkeypatch.setattr(tools, '_driver', lambda actor, computer='agent': fake)
    return fake


@pytest.fixture
def context():
    def bind(**kw):
        return set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1', agent_id='a1', **kw))
    yield bind
    # The test ran in a context of its own: put back an empty one, don't reset.
    set_execution_context(ToolExecutionContext())


async def _call(tool, **params):
    result = await ResilientToolManager().run_tool(tool, params, max_retries=1, attempt_recovery=False)
    assert result.success, result.error
    return getattr(result.data, 'content', result.data)


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith('computer_action ')]


def _field(line, name):
    return dict(part.split('=', 1) for part in line.split()[1:])[name]


async def test_each_action_is_logged_with_its_time_and_the_gap_before_it(driver, context, caplog):
    caplog.set_level(logging.INFO, logger='cognitrix.log')
    context()
    token = timing.start_turn()
    try:
        await _call(tools.press_key_in_window, window_id=3, keys='Enter')
        time.sleep(0.05)  # the model "thinking"
        await _call(tools.scroll_window, window_id=3, direction='down')
        summary = timing.turn_summary()
    finally:
        timing.end_turn(token)

    assert [c[0] for c in driver.calls] == ['key', 'scroll']
    first, second = _lines(caplog)
    assert _field(first, 'tool') == 'press_key_in_window'
    assert _field(first, 'computer') == 'sandbox'
    assert float(_field(first, 'action_ms')) >= 15
    assert _field(first, 'gap_ms') == '-'  # nothing before it this turn
    assert (_field(first, 'n'), _field(first, 'looks')) == ('1', '0')
    assert _field(first, 'agent') == 'a1' and _field(first, 'session') == 's1'
    assert _field(second, 'tool') == 'scroll_window'
    assert 40 <= float(_field(second, 'gap_ms')) < 1000
    assert _field(second, 'n') == '2'

    assert summary['actions'] == 2 and summary['looks'] == 0
    assert summary['action_s'] >= 0.03
    assert 0.04 <= summary['gap_s'] < 1
    assert timing.turn_summary() is None  # the turn is over


async def test_which_computer_each_action_worked_on(driver, context, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger='cognitrix.log')
    context()
    await _call(tools.press_key_in_window, window_id=1, keys='a', computer='person')
    assert _field(_lines(caplog)[-1], 'computer') == 'local'
    # Outside a turn there is nothing to compare with.
    assert _field(_lines(caplog)[-1], 'n') == '-'

    # A paired PC: the call goes to the PC and is timed all the same.
    from cognitrix.computer.paired import turn as paired_turn

    async def remote(tool, params):
        return 'confirmed: Pressed a on the PC.'
    monkeypatch.setattr(paired_turn, 'run_remote', remote)
    context(device='pc-1')
    assert 'on the PC' in await _call(tools.press_key_in_window, window_id=1, keys='a')
    assert _field(_lines(caplog)[-1], 'computer') == 'paired_pc'
    assert len(driver.calls) == 1  # not run here

    context(browser='br-1')
    await _call(tools.press_key_in_window, window_id=1, keys='a')
    assert _field(_lines(caplog)[-1], 'computer') == 'browser'


async def test_other_tools_are_not_timed(context, caplog):
    from cognitrix.tools.base import Tool

    caplog.set_level(logging.INFO, logger='cognitrix.log')
    context()

    async def go():
        return 'ok'
    tool = Tool(name='Some Tool', description='d', parameters={})
    tool.run = lambda **kw: go()
    token = timing.start_turn()
    try:
        await ResilientToolManager().run_tool(tool, {}, max_retries=1, attempt_recovery=False)
        assert timing.turn_summary() is None
    finally:
        timing.end_turn(token)
    assert _lines(caplog) == []


async def test_a_timing_error_never_breaks_the_action(driver, context, caplog, monkeypatch):
    context()

    def broken(*a, **kw):
        raise RuntimeError('boom')
    monkeypatch.setattr(timing, 'which', broken)
    assert 'Pressed Enter' in await _call(tools.press_key_in_window, window_id=3, keys='Enter')
    assert driver.calls == [('key', 3, 'Enter')]


def test_looks_are_counted_and_overlapping_calls_have_no_negative_gap():
    stats = timing.TurnStats()
    assert stats.record('a', 'Look At Window', 0.0, 1.0) == (None, 1, 1)
    # A call made beside the first one, starting before it ended.
    gap, count, looks = stats.record('a', 'Click Element', 0.5, 1.2)
    assert gap == 0.0 and (count, looks) == (2, 1)
    gap, _, _ = stats.record('a', 'Look At Window', 3.2, 3.5)
    assert gap == pytest.approx(2.0)
    # Another agent in the same turn gets its own counts/gaps without inflating the lead's totals.
    assert stats.record('b', 'Scroll Window', 4.0, 4.1) == (None, 1, 0)
    assert stats.record('b', 'Look At Window', 4.6, 4.8) == (pytest.approx(0.5), 2, 1)
    assert stats.summary() == {'actions': 3, 'looks': 2, 'action_s': pytest.approx(2.0), 'gap_s': pytest.approx(2.0)}
    assert stats.helper_summary() == {
        'b': {'actions': 2, 'looks': 1, 'action_s': pytest.approx(0.3), 'gap_s': pytest.approx(0.5)},
    }


def test_computer_tool_names():
    assert timing.tool_name('Look At Window') == 'Look At Window'
    assert timing.tool_name('look_at_window') == 'Look At Window'
    assert timing.tool_name('Bash') is None


async def test_the_turn_record_gets_a_computer_summary():
    from cognitrix.sessions.base import _computer_timing

    assert _computer_timing() == {}
    token = timing.start_turn()
    try:
        assert _computer_timing() == {}
        with timing.action('Look At Window', {}):
            pass
        assert _computer_timing()['computer']['actions'] == 1
        assert _computer_timing()['computer']['looks'] == 1
    finally:
        timing.end_turn(token)


async def test_helper_actions_inheriting_lead_turn_do_not_leak_into_lead_totals(driver, context, caplog):
    caplog.set_level(logging.INFO, logger='cognitrix.log')
    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-lead', agent_id='a-lead'))
    token = timing.start_turn()
    try:
        await _call(tools.press_key_in_window, window_id=1, keys='a')

        # Helper runs inside the lead's turn via an inherited ContextVar (no start_turn()).
        async def run_helper():
            set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-helper', agent_id='a-helper'))
            await _call(tools.press_key_in_window, window_id=2, keys='b')
            await _call(tools.scroll_window, window_id=2, direction='down')

        await asyncio.create_task(run_helper())
        await _call(tools.scroll_window, window_id=1, direction='up')
        lead_summary = timing.turn_summary()
    finally:
        timing.end_turn(token)

    assert lead_summary is not None
    assert lead_summary['actions'] == 2
    assert lead_summary['looks'] == 0

    lines = _lines(caplog)
    assert len(lines) == 4
    lead_lines = [ln for ln in lines if _field(ln, 'agent') == 'a-lead']
    helper_lines = [ln for ln in lines if _field(ln, 'agent') == 'a-helper']
    assert [_field(ln, 'n') for ln in lead_lines] == ['1', '2']
    assert [_field(ln, 'n') for ln in helper_lines] == ['1', '2']
    assert _field(helper_lines[0], 'gap_ms') == '-'
    assert float(_field(helper_lines[1], 'gap_ms')) >= 0


async def test_lead_with_no_computer_actions_stays_none_when_only_helper_acts(driver, context):
    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-lead', agent_id='a-lead'))
    token = timing.start_turn()
    try:
        async def run_helper():
            set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-helper', agent_id='a-helper'))
            await _call(tools.press_key_in_window, window_id=2, keys='x')

        await asyncio.create_task(run_helper())
        assert timing.turn_summary() is None
    finally:
        timing.end_turn(token)


async def test_nested_helper_turn_via_live_session_and_bind_turn_are_isolated(driver, context):
    from cognitrix.sessions.base import live_session

    # Simulate Session.__call__ for lead, then nested Session.__call__ for helper
    # (where execution context still holds the lead's ids when start_turn runs).
    lead_live = live_session.set(types.SimpleNamespace(id='s-lead', agent_id='a-lead'))
    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-lead', agent_id='a-lead'))
    lead_token = timing.start_turn()
    try:
        await _call(tools.press_key_in_window, window_id=1, keys='a')

        async def nested_session_helper():
            helper_live = live_session.set(types.SimpleNamespace(id='s-helper', agent_id='a-helper'))
            helper_token = timing.start_turn()
            try:
                set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-helper', agent_id='a-helper'))
                await _call(tools.press_key_in_window, window_id=2, keys='b')
                await _call(tools.scroll_window, window_id=2, direction='down')
                return timing.turn_summary()
            finally:
                timing.end_turn(helper_token)
                live_session.reset(helper_live)

        helper_summary = await asyncio.create_task(nested_session_helper())

        # Also simulate a forked skill with an anonymous delegated_execution_context using bind_turn.
        skill_stats = timing.TurnStats(agent='skill:demo')
        anon_ctx = set_execution_context(ToolExecutionContext(user_id='u1'))
        try:
            with timing.bind_turn(skill_stats):
                await _call(tools.press_key_in_window, window_id=3, keys='c')
        finally:
            set_execution_context(ToolExecutionContext(user_id='u1', session_id='s-lead', agent_id='a-lead'))
            del anon_ctx

        lead_summary = timing.turn_summary()
    finally:
        timing.end_turn(lead_token)
        live_session.reset(lead_live)

    assert helper_summary['actions'] == 2
    assert skill_stats.summary()['actions'] == 1
    assert lead_summary['actions'] == 1


def test_turn_stats_properties_acquire_lock():
    import threading

    class TrackingLock:
        def __init__(self):
            self._inner = threading.Lock()
            self.acquires = 0

        def __enter__(self):
            self.acquires += 1
            self._inner.acquire()
            return self

        def __exit__(self, *exc):
            self._inner.release()
            return False

    stats = timing.TurnStats(agent='lead', session='s1')
    tracker = TrackingLock()
    stats._lock = tracker
    stats.record('lead', 'Look At Window', 0.0, 0.5, session='s1')
    stats.record('lead', 'Click Element', 1.5, 2.0, session='s1')
    before = tracker.acquires

    assert stats.actions == 2
    assert stats.looks == 1
    assert stats.action_s == pytest.approx(1.0)
    assert stats.gap_s == pytest.approx(1.0)
    assert tracker.acquires == before + 4


def test_helper_summary_disambiguates_colliding_keys_including_none_session():
    stats = timing.TurnStats(agent='lead', session='s-lead')
    # Helper 'h1' with session 's2', then same agent 'h1' with session=None: must not overwrite.
    stats.record('h1', 'Look At Window', 0.0, 0.2, session='s2')
    stats.record('h1', 'Click Element', 1.0, 1.3, session=None)
    # Same agent 'h1' with another session 's3', plus an adversarial agent named 'h1@s3' with session=None.
    stats.record('h1', 'Scroll Window', 2.0, 2.1, session='s3')
    stats.record('h1@s3', 'Press Key In Window', 3.0, 3.4, session=None)
    # Session-only helper ('foo', None) followed by agent-only helper (None, 'foo'): must not overwrite.
    stats.record('-', 'Look At Window', 4.0, 4.5, session='foo')
    stats.record('foo', 'Click Element', 5.0, 5.2, session=None)

    helpers = stats.helper_summary()
    assert len(helpers) == 6
    assert helpers['h1'] == {'actions': 1, 'looks': 1, 'action_s': 0.2, 'gap_s': 0.0}
    assert helpers['h1#2'] == {'actions': 1, 'looks': 0, 'action_s': 0.3, 'gap_s': 0.0}
    assert helpers['h1@s3'] == {'actions': 1, 'looks': 0, 'action_s': 0.1, 'gap_s': 0.0}
    assert helpers['h1@s3#2'] == {'actions': 1, 'looks': 0, 'action_s': 0.4, 'gap_s': 0.0}
    assert helpers['foo'] == {'actions': 1, 'looks': 1, 'action_s': 0.5, 'gap_s': 0.0}
    assert helpers['foo#2'] == {'actions': 1, 'looks': 0, 'action_s': 0.2, 'gap_s': 0.0}


async def test_forked_skill_turn_stats_falls_back_to_agent_name_when_id_is_none(monkeypatch):
    from cognitrix import agents, models
    from cognitrix.skills.executor import SkillExecutor
    from cognitrix.skills.models import SkillManifest

    bound_stats: list[timing.TurnStats] = []

    class FakeTool:
        def __init__(self, name):
            self.name = name

        def to_dict_format(self):
            return {'type': 'function', 'function': {'name': self.name}}

    class FakeResp:
        def __init__(self, tool_calls):
            self.tool_calls = tool_calls
            self.current_chunk = ''

    def run_fork(ephemeral_id):
        responses = iter([FakeResp([{'name': 'Read', 'arguments': {}}]), FakeResp([])])

        async def llm(_messages, **_kwargs):
            resp = next(responses)

            async def stream():
                yield resp

            return stream()

        class FakeAgent:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
                self.id = ephemeral_id

        class FakeAgentManager:
            def __init__(self, agent):
                self.agent = agent

            def formatted_system_prompt(self):
                return self.agent.system_prompt

            async def call_tools(self, _calls):
                bound_stats.append(timing._turn.get())
                return {'type': 'tool_calls_result', 'result': []}

        monkeypatch.setattr(models, 'Agent', FakeAgent)
        monkeypatch.setattr(agents.base, 'AgentManager', FakeAgentManager)
        parent = types.SimpleNamespace(agent=types.SimpleNamespace(tools=[FakeTool('Read')]))
        executor = SkillExecutor(parent, llm)
        manifest = SkillManifest(name='demo-skill', description='d', body='prompt', context='fork')

        async def go():
            async for _ in executor._execute_forked('prompt', manifest, None):
                pass

        return go()

    await run_fork(None)
    await run_fork('agent-42')

    assert len(bound_stats) == 2
    assert bound_stats[0] is not None and bound_stats[0].agent == 'skill:demo-skill'
    assert bound_stats[1] is not None and bound_stats[1].agent == 'agent-42'
