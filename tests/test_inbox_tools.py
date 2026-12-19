"""Check Inbox and Manage Inbox agent tools (cognitrix/tools/inbox.py)."""
from types import SimpleNamespace

import pytest

from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

BODY = 'Open the sheet, total each column, then write a two-line summary of the week.'


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'inbox_tools.db'))
    await _ensure_schema()
    feedback = []

    async def record_feedback(user, verdict, title):
        feedback.append((user, verdict, title))

    monkeypatch.setattr('cognitrix.assistant.proactivity.record_feedback', record_feedback)
    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1'))
    yield feedback
    set_execution_context(ToolExecutionContext())


async def _call(tool, **params):
    return (await tool.run(**params)).outcome


async def _alert(title, user='u1'):
    from cognitrix.tasks.automation import create_notification

    await create_notification(user, title, f'{title} details')
    from cognitrix.tasks.automation import AgentNotification

    rows = await AgentNotification.find({'user_id': user}) or []
    return next(r for r in rows if r.title == title)


async def _offer(title, user='u1'):
    from cognitrix.tasks.standing import AgentOffer

    row = AgentOffer(user_id=user, agent_id='a-helper', agent_name='Helper', title=title,
                     details='Noticed something', plan='Do the thing')
    await row.save()
    return row


async def _unread(user='u1'):
    from cognitrix.tasks.automation import unread_notifications

    return {r.title for r in await unread_notifications(user)}


async def test_check_inbox_lists_each_kind_with_ids(db):
    from cognitrix.skills import drafts
    from cognitrix.tools.inbox import check_inbox

    alert = await _alert('Build failed')
    offer = await _offer('Draft replies to 3 emails')
    draft = await drafts.create_draft('u1', 'weekly-report', 'Write the weekly report', BODY,
                                      agent_name='Helper')
    await _alert('Not yours', user='u2')

    out = await _call(check_inbox)
    assert out.status == 'success', out.text
    assert '3 items in the Inbox' in out.text
    assert f'Build failed: Build failed details (id {alert.id}' in out.text
    assert 'Helper offers: Draft replies to 3 emails' in out.text and str(offer.id) in out.text
    assert 'weekly-report' in out.text and str(draft.id) in out.text
    assert 'Not yours' not in out.text

    only = await _call(check_inbox, kind='alerts')
    assert 'Build failed' in only.text and 'Draft replies' not in only.text
    assert (await _call(check_inbox, kind='approvals')).text == 'No approvals wait in the Inbox.'
    assert (await _call(check_inbox, kind='nonsense')).status == 'error'


async def test_dismiss_alerts_and_offers_by_id(db):
    from cognitrix.tasks import standing
    from cognitrix.tools.inbox import manage_inbox

    alert = await _alert('Build failed')
    keep = await _alert('Keep me')
    offer = await _offer('Tidy downloads')
    other = await _alert('Not yours', user='u2')

    out = await _call(manage_inbox, action='dismiss', item_ids=[str(alert.id), str(offer.id), str(other.id)])
    assert out.status == 'success', out.text
    assert 'Dismissed 2' in out.text
    assert any('not in the Inbox' in w for w in out.warnings)
    assert await _unread() == {'Keep me'}
    assert await _unread('u2') == {'Not yours'}
    assert (await standing.AgentOffer.get(offer.id)).status == standing.OFFER_DISMISSED
    assert db == [('u1', 'dismissed', 'Tidy downloads')]
    # A comma-separated string works too; an answered offer is reported, not re-dismissed.
    again = await _call(manage_inbox, action='dismiss', item_ids=f'{keep.id}, {offer.id}')
    assert again.status == 'success' and 'Dismissed 1' in again.text
    assert any('already answered' in w for w in again.warnings)


async def test_dismiss_all_by_kind(db):
    from cognitrix.tasks import standing
    from cognitrix.tools.inbox import manage_inbox

    await _alert('One')
    await _alert('Two')
    offer = await _offer('An offer')

    out = await _call(manage_inbox, action='dismiss_all', kind='alerts')
    assert out.text == 'Dismissed 2 alerts.'
    assert await _unread() == set()
    assert (await standing.AgentOffer.get(offer.id)).status == standing.OFFER_PENDING
    await _alert('Three')
    out = await _call(manage_inbox, action='dismiss_all')
    assert out.text == 'Dismissed 1 alert and 1 offer.'
    refused = await _call(manage_inbox, action='dismiss_all', kind='approvals')
    assert refused.status == 'error' and 'never dismissed in bulk' in refused.text


async def test_approvals_and_questions_are_left_to_the_person(db, monkeypatch):
    from cognitrix.tools.inbox import manage_inbox

    async def items_for(user_key, *, admin=False):
        return [{'kind': 'approval', 'id': 'ap-1', 'tool_name': 'bash', 'href': '/tasks/t1'},
                {'kind': 'approval', 'source': 'chat', 'id': 'ap-2', 'tool_name': 'write', 'agent_name': 'Coder',
                 'details': 'Overwrites app.py', 'href': '/home?chat=s9'},
                {'kind': 'question', 'id': 'q-1', 'agent_name': 'Designer', 'href': '/home?chat=s3',
                 'question': {'questions': [{'prompt': 'Which draft?'}]}}]

    monkeypatch.setattr('cognitrix.assistant.inbox.items_for', items_for)
    from cognitrix.tools.inbox import check_inbox

    listed = (await _call(check_inbox)).text
    assert 'Approvals (only the person answers these):' in listed
    assert 'write waits for a yes in a chat with Coder: Overwrites app.py (id ap-2, at /home?chat=s9)' in listed
    assert 'Designer asks: Which draft? (id q-1, at /home?chat=s3)' in listed
    out = await _call(manage_inbox, action='dismiss', item_ids=['ap-1'])
    assert out.status == 'error' and 'Only the person answers approvals' in out.text and '/tasks/t1' in out.text
    out = await _call(manage_inbox, action='accept_offer', item_ids=['ap-1'])
    assert out.status == 'error' and 'Only the person answers approvals' in out.text


async def test_accept_offer_starts_the_agents_chat(db, monkeypatch):
    import cognitrix.agents.access as access
    from cognitrix.sessions import agent_chats
    from cognitrix.tasks import standing
    from cognitrix.tools.inbox import manage_inbox

    helper = SimpleNamespace(id='a-helper', name='Helper')
    started = []

    async def find(user_key, *, agent_id=None, name=None):
        return helper if agent_id == 'a-helper' else None

    async def create_chat(user_key, agent, meta):
        return SimpleNamespace(id='chat-9')

    monkeypatch.setattr(access, 'find_visible_agent', find)
    monkeypatch.setattr(agent_chats, 'create_chat', create_chat)
    monkeypatch.setattr(agent_chats, 'send_turn', lambda u, a, s, text: started.append((u, a.name, s.id)))
    offer = await _offer('Draft replies')

    two = await _call(manage_inbox, action='accept_offer', item_ids=[str(offer.id), 'x'])
    assert two.status == 'error' and 'one item at a time' in two.text
    out = await _call(manage_inbox, action='accept_offer', item_ids=[str(offer.id)])
    assert out.status == 'success', out.text
    assert 'Helper is doing it' in out.text and 'chat-9' in out.text
    assert started == [('u1', 'Helper', 'chat-9')]
    row = await standing.AgentOffer.get(offer.id)
    assert row.status == standing.OFFER_ACCEPTED and row.session_id == 'chat-9'
    assert db == [('u1', 'useful', 'Draft replies')]
    assert (await _call(manage_inbox, action='accept_offer', item_ids=[str(offer.id)])).status == 'error'


async def test_reject_and_approve_skill_drafts(db, monkeypatch):
    from cognitrix.skills import drafts
    from cognitrix.tools.inbox import manage_inbox

    one = await drafts.create_draft('u1', 'one-skill', 'First', BODY)
    two = await drafts.create_draft('u1', 'two-skill', 'Second', BODY)
    saved = []

    async def approve(row, decided_by, *, everyone=False):
        saved.append((row.name, decided_by, everyone))
        return SimpleNamespace(name=row.name)

    monkeypatch.setattr(drafts, 'approve', approve)
    out = await _call(manage_inbox, action='reject_skill_draft', item_ids=[str(one.id)])
    assert out.status == 'success' and 'one-skill' in out.text
    assert (await drafts.SkillDraft.get(one.id)).status == drafts.REJECTED
    assert (await _call(manage_inbox, action='reject_skill_draft', item_ids=[str(one.id)])).status == 'error'
    out = await _call(manage_inbox, action='approve_skill_draft', item_ids=[str(two.id)])
    assert out.status == 'success' and saved == [('two-skill', 'u1', False)]
    # A draft is never dismissed by mistake.
    three = await drafts.create_draft('u1', 'three-skill', 'Third', BODY)
    out = await _call(manage_inbox, action='dismiss', item_ids=[str(three.id)])
    assert out.status == 'error' and 'skill draft' in out.text


async def test_refused_for_api_keys_and_read_only_turns(db):
    from cognitrix.tools.inbox import check_inbox, manage_inbox

    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1', read_only=True))
    assert (await _call(check_inbox)).status == 'success'
    out = await _call(manage_inbox, action='dismiss_all', kind='alerts')
    assert out.status == 'error' and 'look only' in out.text
    set_execution_context(ToolExecutionContext())
    assert (await _call(check_inbox)).status == 'error'


async def test_risk_matches_the_inbox_page(db):
    from cognitrix.assistant.inbox import items_for
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel
    from cognitrix.safety.permissions import READ_ONLY_TOOLS
    from cognitrix.skills import drafts

    alert = await _alert('Build failed')
    offer = await _offer('Tidy downloads')
    draft = await drafts.create_draft('u1', 'weekly-totals', 'Totals', BODY)
    await items_for('u1')  # what Check Inbox reads
    detect = DestructiveOpDetector().analyze
    assert detect('check_inbox', {}).risk_level == RiskLevel.LOW
    # Alerts the agent has seen run, as on the Inbox page.
    assert detect('manage_inbox', {'action': 'dismiss', 'item_ids': [str(alert.id)]}).risk_level == RiskLevel.LOW
    assert detect('manage_inbox', {'action': 'dismiss_all', 'kind': 'alerts'}).risk_level == RiskLevel.LOW
    for params in ({'action': 'dismiss_all'}, {'action': 'dismiss_all', 'kind': 'offers'},
                   {'action': 'dismiss', 'item_ids': [str(alert.id), str(offer.id)]},
                   {'action': 'dismiss', 'item_ids': ['never-seen']},
                   {'action': 'accept_offer', 'item_ids': [str(offer.id)]},
                   {'action': 'approve_skill_draft', 'item_ids': [str(draft.id)]},
                   {'action': 'reject_skill_draft', 'item_ids': [str(draft.id)]}):
        risk = detect('manage_inbox', params)
        assert risk.risk_level == RiskLevel.MEDIUM and 'inbox' in risk.categories, params
    # The card names what is being decided.
    assert 'Tidy downloads' in detect('manage_inbox', {'action': 'accept_offer', 'item_ids': [str(offer.id)]}).details
    assert 'Tidy downloads' in detect('manage_inbox', {'action': 'dismiss', 'item_ids': [str(offer.id)]}).details
    assert 'weekly-totals' in detect(
        'manage_inbox', {'action': 'approve_skill_draft', 'item_ids': [str(draft.id)]}).details
    assert 'check_inbox' in READ_ONLY_TOOLS and 'manage_inbox' not in READ_ONLY_TOOLS


async def test_no_card_for_calls_the_tool_refuses(db):
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    detect = DestructiveOpDetector().analyze
    asking = {'action': 'accept_offer', 'item_ids': ['o']}
    assert detect('manage_inbox', asking).risk_level == RiskLevel.MEDIUM
    assert detect('manage_inbox', {'action': 'accept_offer', 'item_ids': ['o', 'p']}).risk_level == RiskLevel.LOW
    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1', read_only=True))
    assert detect('manage_inbox', asking).risk_level == RiskLevel.LOW
    set_execution_context(ToolExecutionContext())  # nobody signed in
    assert detect('manage_inbox', asking).risk_level == RiskLevel.LOW


def test_a_failing_check_asks(monkeypatch):
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    def broken(params):
        raise RuntimeError('boom')

    monkeypatch.setattr('cognitrix.tools.inbox.risk_details', broken)
    risk = DestructiveOpDetector().analyze('manage_inbox', {'action': 'dismiss', 'item_ids': ['a']})
    assert risk.risk_level == RiskLevel.MEDIUM and 'inbox' in risk.categories


def test_the_reviewer_model_never_answers_for_the_inbox(monkeypatch):
    from cognitrix.safety import action_reviewer
    from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel

    monkeypatch.setattr(action_reviewer, 'reviewer_mode', lambda: 'on')
    risk = RiskAssessment(RiskLevel.MEDIUM, ['inbox'], 'Accepts an offer of help')
    assert action_reviewer.should_review(risk, 'task') is False


async def test_check_inbox_pages_through_one_kind(db, monkeypatch):
    from cognitrix.tools import inbox as inbox_tools
    from cognitrix.tools.inbox import check_inbox

    monkeypatch.setattr(inbox_tools, 'MAX_PER_KIND', 2)
    for n in range(5):
        await _alert(f'Alert {n}')
    first = (await _call(check_inbox, kind='alerts')).text
    assert first.count('\n- ') == 3 and 'offset=2' in first  # two items and the "more" line
    last = (await _call(check_inbox, kind='alerts', offset=4)).text
    assert 'items 5–5 of 5' in last and 'more' not in last
    seen = set()
    for offset in (0, 2, 4):
        text = (await _call(check_inbox, kind='alerts', offset=offset)).text
        seen |= {f'Alert {n}' for n in range(5) if f'Alert {n}' in text}
    assert seen == {f'Alert {n}' for n in range(5)}
    assert (await _call(check_inbox, offset=2)).status == 'error'  # offset needs a kind
    assert 'past the end' in (await _call(check_inbox, kind='alerts', offset=9)).text


async def test_dismiss_builds_the_inbox_once(db, monkeypatch):
    from cognitrix.tools import inbox as inbox_tools

    calls = []
    real = inbox_tools._items

    async def counted(user_key):
        calls.append(user_key)
        return await real(user_key)

    monkeypatch.setattr(inbox_tools, '_items', counted)
    out = await _call(inbox_tools.manage_inbox, action='dismiss', item_ids=['x1', 'x2', 'x3'])
    assert out.status == 'error' and len(calls) == 1


async def test_an_agents_decision_is_recorded_as_the_agents(db):
    from cognitrix.skills import drafts
    from cognitrix.tools.inbox import manage_inbox

    set_execution_context(ToolExecutionContext(user_id='u1', session_id='s1', agent_id='a-main'))
    row = await drafts.create_draft('u1', 'agent-skill', 'By an agent', BODY)
    assert (await _call(manage_inbox, action='reject_skill_draft', item_ids=[str(row.id)])).status == 'success'
    assert (await drafts.SkillDraft.get(row.id)).decided_by == 'agent:a-main'


async def test_main_assistant_gets_the_inbox_tools(monkeypatch, tmp_path):
    import json

    from cognitrix.agents import templates
    from cognitrix.assistant import setup
    from cognitrix.models.agent import Agent
    from cognitrix.tools.base import ToolManager

    base = [ToolManager.get_by_name('memory')]
    main = SimpleNamespace(id='m1', owner_id='u1', tools=list(base))
    other = SimpleNamespace(id='o1', owner_id='u1', tools=list(base))

    async def all_agents():
        return [main, other]

    async def get(agent_id):
        agent = {'m1': main, 'o1': other}.get(agent_id)
        if agent is not None and not hasattr(agent, 'save'):
            async def save():
                return None
            agent.save = save
        return agent

    async def pick(owner):
        return main

    monkeypatch.setattr(Agent, 'all', staticmethod(all_agents))
    monkeypatch.setattr(Agent, 'get', staticmethod(get))
    monkeypatch.setattr(setup, 'marked_main_assistant', pick)
    grants = tmp_path / 'grants.json'
    grants.write_text(json.dumps({'done': ['projects']}))
    monkeypatch.setattr(templates, '_grants_path', lambda: grants)

    assert await templates.grant_default_tools() == 1
    assert {'Check Inbox', 'Manage Inbox'} <= {t.name for t in main.tools}
    assert len(other.tools) == 1
    assert 'inbox' in json.loads(grants.read_text())['done']
    # Taken off later: not given back.
    main.tools = list(base)
    assert await templates.grant_default_tools() == 0


def test_every_tool_assistants_get_them_without_a_grant():
    from cognitrix.agents.all_tools import every_tool

    names = {t.name for t in every_tool()}
    assert {'Check Inbox', 'Manage Inbox'} <= names
