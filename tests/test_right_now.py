"""The main assistant's right-now note (agents/right_now.py)."""
import os
import time
from types import SimpleNamespace

from cognitrix.agents import right_now


def test_recent_files_are_todays_top_level_files(tmp_path):
    (tmp_path / 'Documents').mkdir()
    (tmp_path / 'Downloads').mkdir()
    new = tmp_path / 'Documents' / 'report.docx'
    new.write_text('x')
    old = tmp_path / 'Downloads' / 'old.zip'
    old.write_text('x')
    week_ago = time.time() - 7 * 86400
    os.utime(old, (week_ago, week_ago))
    (tmp_path / 'Documents' / '.hidden').write_text('x')
    (tmp_path / 'Documents' / 'sub').mkdir()
    assert right_now.recent_files(tmp_path) == ['Documents/report.docx']


def test_note_goes_on_the_latest_person_message():
    prompt = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'hi'},
              {'role': 'assistant', 'content': 'yo'}, {'role': 'user', 'content': 'finish that'},
              {'role': 'tool', 'content': 'result'}]
    out = right_now.with_user_note(prompt, '<right-now>x</right-now>')
    assert out[0] == prompt[0] and out[1] == prompt[1]
    assert out[3]['content'] == 'finish that\n\n<right-now>x</right-now>'
    assert prompt[3]['content'] == 'finish that'  # not changed in place
    parts = right_now.with_user_note([{'role': 'user', 'content': [{'type': 'text', 'text': 'a'}]}], 'n')
    assert parts[0]['content'][-1] == {'type': 'text', 'text': 'n'}


async def test_note_only_for_the_coordinating_assistant(monkeypatch):
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    async def chats(_user, _sid):
        return ['Plan the offsite']
    monkeypatch.setattr(right_now, 'recent_chats', chats)
    monkeypatch.setattr(right_now, 'helpers_working', lambda _k: 2)
    monkeypatch.setattr(right_now, 'recent_files', lambda: ['Documents/report.docx'])
    monkeypatch.setattr(right_now, 'front_window', lambda: 'Budget.xlsx (Excel)')
    monkeypatch.setattr(right_now, 'window_title_enabled', lambda: True)
    monkeypatch.setattr(right_now, 'enabled', lambda: True)
    main = SimpleNamespace(all_tools=True, tools=[SimpleNamespace(name='Delegate')])
    text = await right_now.note(main, 's1', 'u1')
    assert '"Plan the offsite"' in text and 'Helpers working for them now: 2' in text
    assert 'Documents/report.docx' in text and 'Budget.xlsx (Excel)' in text
    monkeypatch.setattr(right_now, 'window_title_enabled', lambda: False)
    assert 'Budget.xlsx' not in await right_now.note(main, 's1', 'u1')
    assert await right_now.note(SimpleNamespace(all_tools=False, tools=[]), 's1', 'u1') == ''
    monkeypatch.setattr(right_now, 'enabled', lambda: False)
    assert await right_now.note(main, 's1', 'u1') == ''


async def test_no_note_in_turns_other_people_may_read(monkeypatch):
    from cognitrix.safety.permissions import guest_run

    async def chats(_user, _sid):
        return ['Plan the offsite']
    monkeypatch.setattr(right_now, 'recent_chats', chats)
    monkeypatch.setattr(right_now, 'helpers_working', lambda _k: 0)
    monkeypatch.setattr(right_now, 'enabled', lambda: True)
    main = SimpleNamespace(all_tools=True, tools=[SimpleNamespace(name='Delegate')])
    assert await right_now.note(main, 's1', 'u1')
    assert await right_now.note(main, 's1', 'u1', session=SimpleNamespace(incognito=True)) == ''
    assert await right_now.note(main, 's1', 'u1', tool_context=SimpleNamespace(restricted=True)) == ''
    token = guest_run.set(True)
    try:
        assert await right_now.note(main, 's1', 'u1') == ''
    finally:
        guest_run.reset(token)
