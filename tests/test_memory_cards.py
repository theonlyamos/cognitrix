"""People and project cards, and memories shared with the whole team."""
import json
from types import SimpleNamespace

import pytest

from cognitrix.memory import cards, saved
from cognitrix.models.memory import Memory, MemoryChange, MemoryProfile, MemorySettings
from tests.test_session_ownership_routes import _initialize_routes_db


async def _db(tmp_path):
    await _initialize_routes_db(tmp_path)
    for model in (Memory, MemoryChange, MemoryProfile, MemorySettings, cards.MemoryCard):
        await model._create_table_async()


def _llm(reply):
    async def call(messages, stream=False):
        return SimpleNamespace(llm_response=json.dumps(reply), error=None)
    return call


def _llm_about(reply, word):
    """Like ``_llm``, with each card's ids set to the listed memories that hold
    ``word``. The list is newest first to the second, so a fixed 'm1', 'm2'
    names different memories when the clock ticks between two saves."""
    import re

    async def call(messages, stream=False):
        text = '\n'.join(str(m.get('content', '')) for m in messages)
        ids = re.findall(rf'^(m\d+) \|[^\n]*{re.escape(word)}', text, flags=re.M)
        cards_ = [{**card, 'ids': ids} for card in reply['cards']]
        return SimpleNamespace(llm_response=json.dumps({**reply, 'cards': cards_}), error=None)
    return call


AGENT = SimpleNamespace(id='a1', memory={})


async def test_cards_are_written_from_memories_and_used_when_named(tmp_path):
    await _db(tmp_path)
    await saved.add('u1', 'Kofi Mensah runs finance at Acme.', source='user', kind='person')
    await saved.add('u1', 'Kofi prefers calls after 2 PM.', source='user', kind='person')
    await saved.add('u1', 'Likes tea.', source='user')
    reply = {'cards': [
        {'kind': 'person', 'name': 'Kofi Mensah', 'aliases': ['Kofi'], 'ids': ['m1', 'm2'],
         'summary': 'Runs finance at Acme. Prefers calls after 2 PM.'},
        {'kind': 'person', 'name': 'Ama', 'summary': 'Made up.', 'ids': ['m9', 'm3']},
    ]}
    assert await cards.refresh('u1', _llm(reply)) == {'cards': 1}
    card = (await cards.cards_for('u1'))[0]
    assert (card.name, cards.aliases_of(card)) == ('Kofi Mensah', ['Kofi'])
    block = await cards.prompt_block('u1', AGENT, 'Can you email kofi about the invoice?')
    assert 'Prefers calls after 2 PM' in block
    assert await cards.prompt_block('u1', AGENT, 'What about the kofinance report?') == ''
    assert await cards.prompt_block('u1', SimpleNamespace(id='a2', memory={'read_global': False}), 'kofi') == ''


async def test_an_edited_card_survives_a_refresh_and_stale_ones_go(tmp_path):
    await _db(tmp_path)
    await saved.add('u1', 'Project Atlas ships in March.', source='user', kind='project')
    await saved.add('u1', 'Project Atlas is for the Accra office.', source='user', kind='project')
    first = {'cards': [{'kind': 'project', 'name': 'Atlas', 'summary': 'Ships in March.', 'ids': ['m1', 'm2']}]}
    await cards.refresh('u1', _llm(first))
    mine = await cards.save_card('u1', kind='person', name='Esi', summary='My accountant.')
    assert mine.locked
    with pytest.raises(cards.CardError):
        await cards.save_card('u1', kind='person', name='esi', summary='Again.')
    await cards.refresh('u1', _llm({'cards': []}))
    assert [c.name for c in await cards.cards_for('u1')] == ['Esi']
    assert await cards.delete_card('u1', str(mine.id))


async def test_a_shared_memory_reaches_everyone_but_stays_its_owners(tmp_path):
    await _db(tmp_path)
    row, _ = await saved.add('admin', 'Invoices go out on the 25th.', source='user')
    assert await saved.visible_memories('u2', AGENT) == []
    await saved.set_shared(row, True)
    seen = await saved.visible_memories('u2', AGENT)
    assert [m.content for m in seen] == ['Invoices go out on the 25th.']
    assert "shared by the user's team" in await saved.prompt_block('u2', AGENT)
    assert "shared by the user's team" not in await saved.prompt_block('admin', AGENT)
    assert await saved.get_memory('u2', str(row.id)) is None
    assert await saved.visible_memories('u2', SimpleNamespace(id='a2', memory={'read_global': False})) == []
    own, _ = await saved.add('admin', 'Only for one agent.', source='user', scope='agent', agent_id='a1')
    with pytest.raises(saved.MemoryError_):
        await saved.set_shared(own, True)
    await saved.set_shared(row, False)
    assert await saved.visible_memories('u2', AGENT) == []


async def test_forgetting_a_memory_drops_the_cards_drawn_from_it(tmp_path):
    await _db(tmp_path)
    await cards.save_card('u1', kind='person', name='Ama', summary='Likes tea.', locked=False)
    await cards.save_card('u1', kind='person', name='Kofi', summary='Runs the shop.')
    row, _ = await saved.add('u1', 'Ama likes tea', source='user')
    await saved.delete(row, by='user')
    assert [c.name for c in await cards.cards_for('u1')] == ['Kofi'], 'only the card the person locked stays'
    await saved.delete_all('u1')
    assert await cards.cards_for('u1') == []


async def test_a_card_is_not_used_once_a_memory_behind_it_changes(tmp_path, monkeypatch):
    await _db(tmp_path)
    first, _ = await saved.add('u1', 'Kofi Mensah runs finance at Acme.', source='user', kind='person')
    await saved.add('u1', 'Kofi prefers calls after 2 PM.', source='user', kind='person')
    await saved.add('u1', 'Likes tea.', source='user')
    reply = {'cards': [{'kind': 'person', 'name': 'Kofi Mensah', 'ids': ['m1', 'm2'], 'summary': 'Runs finance.'}]}
    await cards.refresh('u1', _llm_about(reply, 'Kofi'))
    assert 'Runs finance' in await cards.prompt_block('u1', AGENT, 'email Kofi Mensah')

    # Moved to one agent by the tidy-up (which leaves cards for its own rewrite): the card
    # still exists, but other agents no longer get it.
    await saved.update(first, scope='agent', agent_id='a9', by='dream')
    assert len(await cards.cards_for('u1')) == 1
    assert await cards.prompt_block('u1', AGENT, 'email Kofi Mensah') == ''

    # The same change by the person drops the written card at once.
    await saved.update(await Memory.get(first.id), scope='global')
    await cards.refresh('u1', _llm_about(reply, 'Kofi'))
    assert 'Runs finance' in await cards.prompt_block('u1', AGENT, 'email Kofi Mensah')
    await saved.update(await Memory.get(first.id), content='Kofi Mensah left Acme.', by='user')
    assert await cards.cards_for('u1') == []
