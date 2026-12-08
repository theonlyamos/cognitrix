"""The page card under an agent's look at a tab in the person's linked browser.

When an agent looks at a tab (Look At Window in the person's browser), the
chat shows a card for that page: its title, its address and a small copy of
the screenshot (cognitrix/browser/act.py ``_page_card``, frontend
SentPageCard). Before agents used the browser by themselves, the only page
cards were for pages the person sent from the extension.
"""
from __future__ import annotations

import base64
import io

import pytest

from tests.test_browser_companion import _link, _Tab, db  # noqa: F401  (fixture)


def _jpeg(width=1600, height=858) -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.new('RGB', (width, height), (30, 120, 200)).save(buf, format='JPEG', quality=70)
    return 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()


@pytest.fixture
def shots_dir(tmp_path, monkeypatch):
    from cognitrix.browser import shots
    monkeypatch.setattr(shots, '_root', lambda: tmp_path / 'browser-shots')
    return tmp_path / 'browser-shots'


@pytest.fixture
async def tab(db, shots_dir):  # noqa: F811
    from cognitrix.browser import act
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    out = await _link(powers=['page', 'act'])
    it = _Tab(out['device_id'])
    it.device_id = out['device_id']
    act.begin_turn('chat-1', out['device_id'], 'Ada', [])
    token = set_execution_context(ToolExecutionContext(user_id='u1', session_id='chat-1', agent_id='a1',
                                                       browser=out['device_id']))
    yield it
    reset_execution_context(token)
    await act.end_turn('chat-1')
    it.close()


LOOK = 'Tab 42 "(3) Home / X" at https://x.com/home\nScreenshot attached: 1600x858 pixels.\nControls (0 of 0):'


async def test_a_look_at_a_tab_gives_the_page_its_title_address_and_picture(tab, shots_dir):
    from cognitrix.browser import act, shots

    tab.replies.append({'ok': True, 'text': LOOK, 'images': [_jpeg()]})
    assert await act.run_in_browser('Look At Window', {'window_id': 42}) == LOOK
    page = act.take_page()
    assert page['url'] == 'https://x.com/home' and page['title'] == '(3) Home / X'
    found = shots.find('u1', page['shot'])
    assert found is not None and found[1] == 'image/jpeg'
    from PIL import Image
    assert Image.open(found[0]).size[0] == shots.LOOK_WIDTH   # a small copy, not the full screenshot
    # Taken once.
    assert act.take_page() is None
    # Only its owner can fetch it.
    assert shots.find('u2', page['shot']) is None


async def test_other_calls_and_odd_answers_give_no_page(tab):
    from cognitrix.browser import act

    tab.replies.append({'ok': True, 'text': 'Clicked.'})
    await act.run_in_browser('Click Element', {'window_id': 42, 'element': 1})
    assert act.take_page() is None
    for text in ('Clicked.', 'Tab 42 "x" at javascript:alert(1)', 'Tab 42 not quoted at https://x.com'):
        tab.replies.append({'ok': True, 'text': text})
        await act.run_in_browser('Look At Window', {'window_id': 42})
        assert act.take_page() is None, text
    # A look with no picture still names the page.
    tab.replies.append({'ok': True, 'text': 'Tab 42 "Say \\"hi\\"" at https://shop.example/a#top'})
    await act.run_in_browser('Look At Window', {'window_id': 42})
    assert act.take_page() == {'url': 'https://shop.example/a#top', 'title': 'Say "hi"', 'shot': ''}


async def test_the_tool_result_carries_the_page_for_the_chat(tab):
    """Through the tool runner, as a model's or a coding agent CLI's call: the outcome has the page."""
    from cognitrix.agents.base import _tool_outcome
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.resilient_tool_wrapper import ResilientToolManager

    tool = ToolManager.get_by_name('look_at_window')
    tab.replies.append({'ok': True, 'text': LOOK, 'images': [_jpeg()]})
    result = await ResilientToolManager().run_tool(tool=tool, params={'window_id': 42, 'computer': 'browser'},
                                                   max_retries=1, attempt_recovery=False)
    assert result.success
    outcome = _tool_outcome(result.data)
    assert outcome.text == LOOK and outcome.page['url'] == 'https://x.com/home'
    dumped = outcome.model_dump()
    assert dumped['page']['title'] == '(3) Home / X' and dumped['page']['shot']

    # A failed look has no card.
    tab.replies.append({'ok': False, 'error': 'gone', 'message': 'That tab is closed.'})
    result = await ResilientToolManager().run_tool(tool=tool, params={'window_id': 42}, max_retries=1,
                                                   attempt_recovery=False)
    assert _tool_outcome(result.data).page is None if result.success else True


def test_outcomes_without_a_page_are_stored_as_before():
    from cognitrix.tools.utils import ToolOutcome
    assert 'page' not in ToolOutcome.success('ok').model_dump()
