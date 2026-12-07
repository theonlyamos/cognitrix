"""Check-ins that act on safe work, and the "Done for you" list with Undo (tasks/standing.py)."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tests.test_onboarding import _ctx, _user, db  # noqa: F401


def _llm():
    from cognitrix.providers.base import LLM

    return LLM(provider='openai', base_url='http://x', api_key='k', model='m')


async def _assistant(owner, standing_settings):
    from cognitrix.agents import Agent

    agent = Agent(name='Main', llm=_llm(), system_prompt='sys', tools=[], owner_id=owner,
                  automation={'standing': standing_settings})
    await agent.save()
    return agent


async def test_acts_setting_and_prompt(db):  # noqa: F811
    from cognitrix.tasks import standing

    user = await _user()
    looks = await _assistant(str(user.id), {'enabled': True, 'brief': {'tell_me': 'mail'}})
    assert standing.settings_of(looks)['acts'] is None
    task = SimpleNamespace(id='t1', owner_id=str(user.id))
    assert 'cannot send, change' in await standing.run_context(task, looks)
    acts = await _assistant(str(user.id), {'enabled': True, 'acts': True, 'brief': {'tell_me': 'mail'}})
    text = await standing.run_context(task, acts)
    assert 'take initiative' in text and 'Report Done' in text
    assert standing.clean_settings({'acts': False}, standing.settings_of(acts))['acts'] is False


async def test_done_for_you_lists_and_undoes(db, monkeypatch):  # noqa: F811
    from cognitrix.api.routes import assistant as routes
    from cognitrix.sessions import agent_chats
    from cognitrix.tasks import standing

    user = await _user()
    me = str(user.id)
    agent = await _assistant(me, {'enabled': True, 'acts': True, 'brief': {'tell_me': 'mail'}})
    task = SimpleNamespace(id='t1', owner_id=me)
    run = SimpleNamespace(id='r1')
    row = await standing.record_done(task, run, agent, 'Filed receipts', 'Moved 12 receipts', 'Move them back')
    assert isinstance(row, standing.AgentOffer)
    # Done rows never count as pending offers.
    assert await routes.list_offers(_ctx(user)) == []
    listed = await routes.list_done(_ctx(user))
    assert [(d['title'], d['status'], d['undo']) for d in listed] == [('Filed receipts', 'done', 'Move them back')]

    sent = {}

    async def create_chat(_me, _agent, started):
        return SimpleNamespace(id='s9')

    monkeypatch.setattr(agent_chats, 'create_chat', create_chat)
    monkeypatch.setattr(agent_chats, 'send_turn', lambda _me, _a, _s, text: sent.setdefault('text', text))

    async def find(_me, agent_id=None, **_kw):
        return agent

    monkeypatch.setattr('cognitrix.agents.access.find_visible_agent', find)
    result = await routes.undo_done(str(row.id), _ctx(user))
    assert result['status'] == 'undone' and 'Move them back' in sent['text']
    with pytest.raises(HTTPException):
        await routes.undo_done(str(row.id), _ctx(user))
    assert (await routes.list_done(_ctx(user)))[0]['status'] == 'undone'


async def test_report_done_refused_when_check_ins_only_look(db):  # noqa: F811
    from cognitrix.tasks import standing

    user = await _user()
    agent = await _assistant(str(user.id), {'enabled': True, 'brief': {'tell_me': 'mail'}})
    result = await standing.record_done(SimpleNamespace(id='t', owner_id=str(user.id)), SimpleNamespace(id='r'),
                                        agent, 'x', 'y', 'z')
    assert isinstance(result, str) and 'Offer Help' in result


async def test_existing_main_assistant_check_ins_start_acting_once(db):  # noqa: F811
    from cognitrix.agents import Agent
    from cognitrix.assistant.setup import OLD_NOT_YET, STARTER_BRIEF, let_checkins_act
    from cognitrix.tasks import standing

    user = await _user()
    agent = await _assistant(str(user.id), {'enabled': True, 'brief': {'not_yet': OLD_NOT_YET}})
    assert await let_checkins_act(agent) is True
    saved = standing.settings_of(await Agent.get(agent.id))
    assert saved['acts'] is True and saved['brief']['not_yet'] == STARTER_BRIEF['not_yet']
    # A later choice is kept.
    saved_agent = await Agent.get(agent.id)
    current = standing.settings_of(saved_agent)
    current['acts'] = False
    await standing.save_settings(saved_agent, current)
    assert await let_checkins_act(await Agent.get(agent.id)) is False
