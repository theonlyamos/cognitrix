"""The person's linked browser, when an agent needs one (cognitrix/browser/act.py, ``route``).

- It is offered only while a linked browser agents can work in is online.
- With no sandboxed computer, or a chat on the person's own computer, opening a
  web address goes to it by itself; otherwise only when the agent names it.
- The window tools stay in it until the agent opens an app, names another
  computer, or its reply ends; then the browser lets go of the tabs.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import cognitrix.agents  # noqa: F401  (attaches call_tools to Agent)
import cognitrix.tools  # noqa: F401  (registers the tools)
from tests.test_browser_companion import _link, _Tab, db  # noqa: F401  (fixture)


@pytest.fixture
async def linked(db):  # noqa: F811
    out = await _link(powers=['page', 'act'])
    tab = _Tab(out['device_id'])
    tab.device_id = out['device_id']
    yield tab
    tab.close()


def _turn_ends(tab):
    return [m for m in tab.sent if m.get('type') == 'turn_end']


def _offer(device_id, prefer=True, owner='chat-9', sites=('shop.example',)):
    from cognitrix.browser import act
    return act.make_offer(owner, 'Ada', list(sites), [{'id': device_id, 'name': 'Chrome on Windows'}], prefer=prefer)


async def test_only_an_online_unpaused_browser_that_lets_agents_act_is_offered(linked):
    from cognitrix.browser import act

    found = await act.usable_browsers('u1')
    assert [b['id'] for b in found] == [linked.device_id]
    assert await act.usable_browsers('u2') == [] and await act.usable_browsers('') == []
    linked.conn.paused = True
    assert await act.usable_browsers('u1') == []
    linked.conn.paused = False
    linked.conn.powers = ['page']
    assert await act.usable_browsers('u1') == []
    linked.conn.powers = ['page', 'act']
    linked.close()
    assert await act.usable_browsers('u1') == []


def test_web_addresses_are_told_from_apps_and_files():
    from cognitrix.browser.act import is_web_address

    for web in ('https://x.com', 'x.com', 'github.com/a/b', 'localhost:3000', 'www.bbc.co.uk/news'):
        assert is_web_address(web), web
    for other in ('notepad', 'notepad.exe', 'Google Chrome', 'C:/Users/a', '/usr/bin/x', 'report.pdf', 'notes.yaml',
                  'readme.rst', '1.2.3.4', ''):
        assert not is_web_address(other), other


def test_the_agent_is_told_when_to_use_it():
    from cognitrix.browser import act

    preferred = act.offer_prompt(_offer('d1', prefer=True))
    assert 'Chrome on Windows' in preferred and 'opens it there by itself' in preferred
    asked = act.offer_prompt(_offer('d1', prefer=False))
    assert 'only when they ask you to' in asked
    assert "computer='browser'" in preferred and "computer='browser'" in asked
    assert act.offer_prompt(None) == ''


def test_which_calls_go_to_the_browser():
    from cognitrix.browser import act

    for prefer in (True, False):
        token = act.enter_offer(_offer('d1', prefer=prefer))
        try:
            assert act.routed_browser('open_app', {'target': 'https://shop.example'}) == ('d1' if prefer else '')
            assert act.routed_browser('List Windows', {'computer': 'browser'}) == 'd1'
            assert act.routed_browser('list_windows', {'computer': "person's browser"}) == 'd1'
            assert act.routed_browser('open_app', {'target': 'Notepad'}) == ''
            assert act.routed_browser('list_windows', {}) == ''  # nothing moved yet
            assert act.routed_browser('bash', {'computer': 'browser'}) == ''  # not a window tool
            # The agent's own browser is not the person's.
            assert act.routed_browser('list_windows', {'computer': 'agent browser'}) == ''
            assert act.routed_browser('list_windows', {'computer': 'sandbox_browser'}) == ''
        finally:
            act.leave_offer(token)
    assert act.routed_browser('list_windows', {'computer': 'browser'}) == ''  # no linked browser offered


async def test_the_window_tools_follow_the_agent_in_and_out(linked):
    from cognitrix.browser import act
    from cognitrix.tools.resilient_tool_wrapper import _follow_into_browser
    from cognitrix.tools.utils import (
        ToolExecutionContext,
        current_execution_context,
        reset_execution_context,
        set_execution_context,
    )

    offer = _offer(linked.device_id, prefer=True)
    offer_token = act.enter_offer(offer)
    token = set_execution_context(ToolExecutionContext(user_id='u1', session_id='chat-9', agent_id='a1'))
    try:
        assert await _follow_into_browser('List Windows', {}) == (None, '')  # not in the browser yet
        bound, _left = await _follow_into_browser('Open App', {'target': 'shop.example/orders'})
        assert bound is not None and current_execution_context().browser == linked.device_id
        assert act.in_browser_turn('open_app', {'target': 'shop.example'})
        assert await act.run_in_browser('Open App', {'target': 'shop.example/orders'}) == 'done'
        reset_execution_context(bound)
        call = linked.calls[-1]
        assert call['ctx']['session_id'] == 'chat-9' and call['ctx']['sites'] == ['shop.example']
        # It stays there for calls that don't say where.
        bound, _left = await _follow_into_browser('Click Element', {'window_id': 3, 'element': 4})
        assert current_execution_context().browser == linked.device_id
        assert act.turn_key() == offer['key']
        reset_execution_context(bound)
        # Opening an app moves the tools out, and the browser lets go of the tabs.
        assert await _follow_into_browser('Open App', {'target': 'Notepad'}) == (None, '')
        assert act.offer_browser_id(offer) == ''
        assert [m['session_id'] for m in _turn_ends(linked)] == ['chat-9']
        assert not act.in_browser_turn('list_windows', {})
        # And naming it brings them back; naming the agent's own computer leaves again.
        bound, _left = await _follow_into_browser('List Windows', {'computer': 'browser'})
        assert bound is not None
        reset_execution_context(bound)
        assert await _follow_into_browser('List Windows', {'computer': 'agent'}) == (None, '')
        assert act.offer_browser_id(offer) == ''
    finally:
        reset_execution_context(token)
        act.leave_offer(offer_token)
        await act.switch_back(offer)


async def test_a_call_checked_as_a_tab_is_not_run_on_a_real_screen_after_the_tools_left(linked):
    """The calls of one batch are all checked before the first runs. One checked as work in a
    browser tab must not land on the person's screen because an earlier call opened an app."""
    from cognitrix.browser import act
    from cognitrix.safety.destructive_ops import DestructiveOpDetector
    from cognitrix.tools.resilient_tool_wrapper import _follow_into_browser
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    offer = _offer(linked.device_id, prefer=True)
    offer_token = act.enter_offer(offer)
    token = set_execution_context(ToolExecutionContext(user_id='u1', session_id='chat-9', agent_id='a1'))
    try:
        bound, _left = await _follow_into_browser('Open App', {'target': 'shop.example'})
        reset_execution_context(bound)
        click = {'window_id': 3, 'x': 10, 'y': 20}
        # The batch [open Notepad, click] is checked while the tools are in the browser...
        assert DestructiveOpDetector().analyze('click_in_window', click).categories == [act.TAB_CATEGORY]
        # ...then Notepad opens, which moves them out, and the click is refused, not run.
        assert await _follow_into_browser('Open App', {'target': 'Notepad'}) == (None, '')
        bound, left = await _follow_into_browser('Click In Window', click)
        assert bound is None and "left the person's browser" in left
        # Called again, it is checked for where it really goes, and runs there.
        assert DestructiveOpDetector().analyze('click_in_window', click).categories != [act.TAB_CATEGORY]
        assert await _follow_into_browser('Click In Window', click) == (None, '')
    finally:
        reset_execution_context(token)
        act.leave_offer(offer_token)
        await act.switch_back(offer)


async def test_a_step_in_the_browser_that_pays_is_still_asked_before_it_runs(linked):
    from cognitrix.browser import act
    from cognitrix.safety.destructive_ops import DestructiveOpDetector
    from cognitrix.tools.resilient_tool_wrapper import _follow_into_browser
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    offer = _offer(linked.device_id, prefer=True)
    offer_token = act.enter_offer(offer)
    token = set_execution_context(ToolExecutionContext(user_id='u1', session_id='chat-9', agent_id='a1'))
    try:
        risk = DestructiveOpDetector().analyze('open_app', {'target': 'https://shop.example'})
        assert risk.categories == [act.TAB_CATEGORY]  # the person's tab, not their screen
        bound, _left = await _follow_into_browser('Click Element', {'window_id': 1, 'element': 9, 'computer': 'browser'})
        linked.replies.append({'ok': False, 'error': 'needs_ok', 'message': 'Press "Pay now" on shop.example'})
        assert 'needs the person' in await act.run_in_browser('Click Element', {'window_id': 1, 'element': 9})
        reset_execution_context(bound)
        # Checked before the repeat runs (nothing bound yet): it asks.
        risk = DestructiveOpDetector().analyze('click_element', {'window_id': 1, 'element': 9})
        assert risk.categories == [act.COMMIT_CATEGORY] and 'Pay now' in risk.details
    finally:
        reset_execution_context(token)
        act.leave_offer(offer_token)
        await act.switch_back(offer)


async def test_a_task_step_finds_its_switched_turn_from_any_call(linked):
    from cognitrix.browser import act

    offer = _offer(linked.device_id, owner='run:r1', sites=())
    offer_token = act.enter_offer(offer)
    try:
        key = await act.switch_to(offer, linked.device_id)
        assert key.startswith('run:r1#')
        step = SimpleNamespace(run_id='r1', task_id='t1', session_id=None, browser=linked.device_id)
        assert act.turn_key(step) == key
        # Another run, or a call that names another browser, does not get it.
        assert act.turn_key(SimpleNamespace(run_id='r2', task_id='t1', session_id=None)) == 'run:r2'
        assert act.turn_key(SimpleNamespace(run_id='r1', task_id='t1', session_id=None, browser='x')) != key
    finally:
        act.leave_offer(offer_token)
        await act.switch_back(offer)
    assert act.turn_browser_id(key) == ''


async def test_a_helper_turn_never_sees_its_callers_offer(linked):
    from cognitrix.browser import act

    offer = _offer(linked.device_id, owner='chat-1', sites=())
    outer = act.enter_offer(offer)
    try:
        await act.switch_to(offer, linked.device_id)
        inner = act.enter_offer(None)  # what every turn does when it has nothing to offer
        try:
            assert act.current_offer() is None
            assert act.turn_browser_id(act.turn_key(SimpleNamespace(id='helper-chat'))) == ''
        finally:
            act.leave_offer(inner)
        assert act.current_offer() is offer
    finally:
        act.leave_offer(outer)
        await act.switch_back(offer)


async def test_a_chat_turn_opens_a_page_in_the_browser_and_lets_go_when_the_reply_ends(linked, monkeypatch):
    """A whole web turn with no sandboxed computer: the page opens in the person's browser, the next window
    tool stays there, and the browser is told when the reply ends."""
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.sessions.base import Session
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.utils import ToolExecutionContext
    from cognitrix.utils.llm_response import LLMResponse

    agent = Agent(name='Ada', llm=LLM(provider='openai', base_url='http://x', api_key='k', model='m'),
                  system_prompt='sys', tools=[ToolManager.get_by_name('list_windows'), ToolManager.get_by_name('open_app')],
                  owner_id='u1', permission_level='allow')
    session = Session(agent_id='a1', user_id='u1')
    await session.save()
    prompts, rounds = [], []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        if 'Write a short title' in str(prompt):
            titled = LLMResponse()
            titled.add_chunk('Order')
            return titled
        rounds.append(1)
        prompts.append(str(prompt[0].get('content') if prompt and isinstance(prompt[0], dict) else prompt))
        response = LLMResponse()
        if len(rounds) == 1:
            response.tool_calls = [{'name': 'Open App', 'arguments': {'target': 'https://shop.example/orders'},
                                    'tool_call_id': 'c1'}]
        elif len(rounds) == 2:
            response.tool_calls = [{'name': 'List Windows', 'arguments': {}, 'tool_call_id': 'c2'}]
        else:
            response.add_chunk('done')
        return response

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    async def out(*args, **kwargs):
        return None

    await session('find my order', agent, 'web', False, out,
                  tool_context=ToolExecutionContext(user_id='u1', session_id=str(session.id), agent_id='a1'))
    assert len(rounds) == 3, session.chat
    assert "The person's own browser" in prompts[0] and 'opens it there by itself' in prompts[0]
    assert [c['tool'] for c in linked.calls] == ['Open App', 'List Windows']
    assert linked.calls[0]['ctx']['session_id'] == str(session.id)
    # The reply ended: the browser was told, and nothing is left switched.
    assert [m['session_id'] for m in _turn_ends(linked)] == [str(session.id)]
    from cognitrix.browser import act
    assert act.current_offer() is None


async def test_an_agent_without_window_tools_or_a_chat_in_the_browser_is_not_offered_it(linked, monkeypatch):
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.sessions.base import Session
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.utils import ToolExecutionContext
    from cognitrix.utils.llm_response import LLMResponse

    prompts = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        if 'Write a short title' in str(prompt):
            titled = LLMResponse()
            titled.add_chunk('Hi')
            return titled
        prompts.append(str(prompt[0].get('content')))
        response = LLMResponse()
        response.add_chunk('ok')
        return response

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))

    async def out(*args, **kwargs):
        return None

    llm = LLM(provider='openai', base_url='http://x', api_key='k', model='m')
    plain = Agent(name='Ada', llm=llm, system_prompt='sys', tools=[ToolManager.get_by_name('read')], owner_id='u1')
    chat = Session(agent_id='a1', user_id='u1')
    await chat.save()
    await chat('hi', plain, 'web', False, out, tool_context=ToolExecutionContext(user_id='u1', session_id=str(chat.id)))
    assert "The person's own browser" not in prompts[-1]

    windows = Agent(name='Ada', llm=llm, system_prompt='sys', tools=[ToolManager.get_by_name('list_windows')],
                    owner_id='u1')
    in_browser = Session(agent_id='a1', user_id='u1', computer=linked.device_id)
    await in_browser.save()
    await in_browser('hi', windows, 'web', False, out,
                     tool_context=ToolExecutionContext(user_id='u1', session_id=str(in_browser.id)))
    assert "The person's own browser" not in prompts[-1] and "## The person's browser" in prompts[-1]
