"""The main assistant: marked at first sign-in, starts with a few tools and finds
the rest, Eager only for new setups, and check-ins that act are reviewed and
never message someone new on their own."""
from types import SimpleNamespace

from tests.test_onboarding import _ctx, _user, db  # noqa: F401


def _llm():
    from cognitrix.providers.base import LLM

    return LLM(provider='openai', base_url='http://x', api_key='k', model='m')


async def _agent(owner, name='Assistant', **kw):
    from cognitrix.agents import Agent

    agent = Agent(name=name, llm=_llm(), system_prompt='sys', tools=[], owner_id=owner, **kw)
    await agent.save()
    return agent


# --- tools on demand -----------------------------------------------------------

def test_every_tool_agent_starts_with_find_tools_and_essentials():
    from cognitrix.agents.all_tools import every_tool
    from cognitrix.tools import code_mode

    main = SimpleNamespace(name='Main', all_tools=True, tools=every_tool(), tool_mode={'on_demand': False},
                           tool_permissions={}, permission_level='auto')
    plain = SimpleNamespace(name='Plain', all_tools=None, tools=every_tool(), tool_mode={},
                            tool_permissions={}, permission_level='auto')
    # Every tool always loads on demand, even when the switch was turned off.
    assert code_mode.tool_mode(main)['on_demand'] is True
    assert 'Find Tools' in {t.name for t in main.tools}

    formatted = [t.to_dict_format() for t in every_tool()]
    sent = {code_mode._key(code_mode._schema_name(s)) for s in code_mode.sent_schemas(formatted, set(), main)}
    assert {'find tools', 'read', 'webfetch', 'delegate', 'create task'} <= sent
    assert 'send email' not in sent and 'pay' not in sent
    assert len(sent) < 30 < len(formatted)
    plain_sent = {code_mode._key(code_mode._schema_name(s)) for s in code_mode.sent_schemas(formatted, set(), plain)}
    assert 'read' not in plain_sent

    note = code_mode.find_tools_note(main)
    assert 'every tool in the app' in note and 'find_tools' in note and 'send_email' in note
    assert 'every tool in the app' not in code_mode.find_tools_note(plain)


# --- marked main assistant --------------------------------------------------------

async def test_first_sign_in_marks_the_main_assistant_and_starts_eager(db):  # noqa: F811
    from cognitrix.agents import Agent
    from cognitrix.api.routes import onboarding
    from cognitrix.assistant import proactivity
    from cognitrix.assistant.setup import marked_main_assistant
    from cognitrix.tasks import standing

    user = await _user()
    result = await onboarding.create_default_assistant(
        onboarding.AssistantSetup(provider='openai', model='gpt-4o', api_key='sk-mine-123456',
                                  proactive=False, starter_team=False), _ctx(user))
    agent = await Agent.find_one({'id': result['agent']['id']})
    assert standing.settings_of(agent)['primary'] and not standing.settings_of(agent)['enabled']
    assert str((await marked_main_assistant(str(user.id))).id) == str(agent.id)
    settings = await proactivity.get_settings(str(user.id))
    assert settings.level == 'eager' and settings.daily_tokens == proactivity.NEW_SETUP_DAILY_TOKENS
    # Someone who never set a level is on Balanced.
    assert (await proactivity.get_settings('someone-else')).level == 'balanced'


async def test_only_a_clear_main_assistant_gets_every_tool(db):  # noqa: F811
    from cognitrix.agents import Agent
    from cognitrix.agents.all_tools import upgrade_main_assistants
    from cognitrix.tasks import standing
    from cognitrix.tasks.automation import AgentNotification

    only = await _agent('solo')
    first = await _agent('two', 'Old helper')
    second = await _agent('two', 'Newer helper')

    assert await upgrade_main_assistants() == 1
    marked = await Agent.get(only.id)
    assert marked.all_tools is True and standing.settings_of(marked)['primary']
    # Two agents and neither made by setup: no guess, they're asked to pick.
    for agent in (first, second):
        assert (await Agent.get(agent.id)).all_tools is None
    notes = await AgentNotification.find({'user_id': 'two'}) or []
    assert any('Pick your main assistant' in n.title for n in notes)
    solo_notes = await AgentNotification.find({'user_id': 'solo'}) or []
    assert any('take more initiative' in n.title for n in solo_notes)

    # Marked once: unmarking it later is the person's choice and is kept.
    current = standing.settings_of(marked)
    current['primary'] = False
    await standing.save_settings(marked, current)
    await upgrade_main_assistants()
    assert not standing.settings_of(await Agent.get(only.id))['primary']
    # And the Eager offer isn't sent twice.
    assert len([n for n in await AgentNotification.find({'user_id': 'solo'}) or []
                if 'take more initiative' in n.title]) == 1


async def test_the_assistant_setup_made_is_picked_among_several(db):  # noqa: F811
    from cognitrix.agents import Agent
    from cognitrix.agents.all_tools import upgrade_main_assistants
    from cognitrix.agents.templates import DEFAULT_ASSISTANT_DESCRIPTION

    made = await _agent('p', 'Jarvis', description=DEFAULT_ASSISTANT_DESCRIPTION)
    other = await _agent('p', 'Side project')
    assert await upgrade_main_assistants() == 1
    assert (await Agent.get(made.id)).all_tools is True
    assert (await Agent.get(other.id)).all_tools is None


# --- acting check-ins -------------------------------------------------------------

def test_acting_checkins_are_reviewed_and_new_people_are_the_persons_call(monkeypatch):
    from cognitrix.safety import action_reviewer
    from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel
    from cognitrix.safety.permissions import acting_checkin

    monkeypatch.setattr(action_reviewer, 'app_setting', lambda key, default='': default)
    assert action_reviewer.reviewer_mode() == 'off'
    token = acting_checkin.set(True)
    try:
        assert action_reviewer.reviewer_mode() == 'unattended'
        send = RiskAssessment(RiskLevel.MEDIUM, ['external_send'], 'sends')
        assert action_reviewer.should_review(send, 'task')
        new = RiskAssessment(RiskLevel.MEDIUM, ['external_send', 'new_recipient'], 'sends')
        assert not action_reviewer.should_review(new, 'task')
        # The agent's own reviewer setting still wins.
        own = action_reviewer.agent_settings.set({'mode': 'off'})
        assert action_reviewer.reviewer_mode() == 'off'
        action_reviewer.agent_settings.reset(own)
    finally:
        acting_checkin.reset(token)


def test_message_calls_and_their_recipients():
    from cognitrix.assistant.contacts import is_message, recipients
    from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel

    send = RiskAssessment(RiskLevel.MEDIUM, ['external_send'], '')
    assert is_message(('Send Email', ''), send)
    assert is_message(('Run Mcp Tool', 'gmail_reply_to_thread'), send)
    assert not is_message(('Publish Artifact', ''), send)
    assert not is_message(('Http Request', ''), send)
    assert not is_message(('Read', ''), RiskAssessment(RiskLevel.LOW, [], ''))

    assert recipients({'to': 'Ada <ADA@Example.com>, bob@example.com', 'cc': ['c@example.com']}) == [
        'ada@example.com', 'bob@example.com', 'c@example.com']
    assert recipients({'tool': 'x', 'arguments': '{"to": [{"email": "d@example.com"}]}'}) == ['d@example.com']
    assert recipients({'thread_id': 't1', 'body': 'hi'}) is None


async def test_checkins_wait_before_messaging_someone_new(db):  # noqa: F811
    from cognitrix.assistant import contacts
    from cognitrix.models.memory import Memory
    from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel
    from cognitrix.safety.permissions import acting_checkin

    send = RiskAssessment(RiskLevel.MEDIUM, ['external_send'], 'sends')
    names = ('Send Email', '')
    # Outside an acting check-in nothing changes.
    assert await contacts.new_people('u1', names, {'to': 'x@example.com'}, send) is None

    await contacts.remember('u1', ['known@example.com'])
    await Memory(user_id='u1', content='Grace (grace@example.com) is my accountant').save()
    token = acting_checkin.set(True)
    try:
        assert await contacts.new_people('u1', names, {'to': 'known@example.com'}, send) is None
        assert await contacts.new_people('u1', names, {'to': 'grace@example.com'}, send) is None
        assert await contacts.new_people('u1', names, {'to': 'known@example.com, new@example.com'},
                                         send) == ['new@example.com']
        # A reply that doesn't say to whom counts as someone new.
        assert await contacts.new_people('u1', ('Run Mcp Tool', 'gmail_reply'), {'thread_id': 't'}, send)
        # Another person's contacts don't count.
        assert await contacts.new_people('u2', names, {'to': 'known@example.com'}, send) == ['known@example.com']
    finally:
        acting_checkin.reset(token)
    asked = contacts.asking(send, ['new@example.com'])
    assert 'new_recipient' in asked.categories and 'new@example.com' in asked.details
