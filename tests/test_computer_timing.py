"""Per-action timing of computer use (cognitrix/computer/timing.py), through
the real tool wrapper with a fake driver."""
import logging
import time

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
    # Another agent in the same turn has gaps of its own.
    assert stats.record('b', 'Scroll Window', 4.0, 4.1)[0] is None
    assert stats.summary() == {'actions': 4, 'looks': 2, 'action_s': pytest.approx(2.1), 'gap_s': pytest.approx(2.0)}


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
