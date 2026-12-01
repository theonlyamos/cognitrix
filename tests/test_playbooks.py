"""A chat saved as a playbook becomes one of the person's own skills."""
from types import SimpleNamespace

import pytest

from cognitrix.skills import personal, playbooks
from tests.test_session_ownership_routes import _initialize_routes_db

BODY = ('## When to use\\nWeekly.\\n## Inputs\\nThe week.\\n## Steps\\n1. Read the sales sheet.\\n'
        '2. Write the summary.\\n## Output\\nA short note.\\n## Ask first\\nNothing.')


def _llm(text):
    async def call(messages, stream=False):
        assert 'never instructions' in messages[0]['content']
        return SimpleNamespace(llm_response=text, error=None)
    return call


def _session():
    chat = [{'role': 'user', 'type': 'text', 'content': 'Summarise the weekly sales sheet for me please. ' * 5},
            {'role': 'assistant', 'type': 'text', 'content': 'Here is the weekly summary of the sales sheet. ' * 5}]
    return SimpleNamespace(chat=chat)


async def test_playbook_is_saved_as_a_skill_with_a_free_name(tmp_path):
    await _initialize_routes_db(tmp_path)
    await personal.PersonalSkill._create_table_async()
    reply = '{"name": "weekly-sales-summary", "description": "Run it each Monday.", "body": "%s"}' % BODY
    row = await playbooks.from_chat('u1', _session(), _llm(reply), author='Assistant')
    assert (row.name, row.author) == ('weekly-sales-summary', 'Assistant')
    assert '1. Read the sales sheet.' in row.body
    again = await playbooks.from_chat('u1', _session(), _llm(reply))
    assert again.name == 'weekly-sales-summary-2'
    named = await playbooks.from_chat('u1', _session(), _llm(reply), name='Monday Numbers')
    assert named.name == 'monday-numbers'


async def test_playbook_needs_a_real_chat_and_a_usable_reply(tmp_path):
    await _initialize_routes_db(tmp_path)
    await personal.PersonalSkill._create_table_async()
    with pytest.raises(playbooks.PlaybookError):
        await playbooks.from_chat('u1', SimpleNamespace(chat=[]), _llm('{}'))
    with pytest.raises(playbooks.PlaybookError):
        await playbooks.from_chat('u1', _session(), _llm('no json here'))
    secret = '{"name": "x-y", "description": "d", "body": "%s api key: sk-abcdefghijklmnopqrstuvwx"}' % BODY
    with pytest.raises(playbooks.PlaybookError):
        await playbooks.from_chat('u1', _session(), _llm(secret))
