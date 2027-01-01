"""Tests for durable channel card lookup and Quick Ask card event forwarding."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from cognitrix.cards import button_message, buttons_of, normalize
from cognitrix.channels.base import ButtonPress
from cognitrix.channels.service import ChannelService
from cognitrix.models.chat_channel import ChatChannel
from cognitrix.session_ownership import claim_new
from cognitrix.sessions import quick_ask as qa
from cognitrix.sessions.base import Session
from cognitrix.sessions.messages import SessionMessage
from tests.test_chat_channels import FakeTransport

SAMPLE_CARD_SPEC = {
    'title': 'Weekly sales',
    'subtitle': 'Nov 7-13',
    'fields': [{'label': 'Revenue', 'value': '$48,210', 'change': '+12%', 'tone': 'good'}],
    'buttons': [
        {'label': 'Email to team', 'action': 'email_team', 'style': 'primary'},
        {'label': 'Look into refunds', 'value': 'linen'},
    ],
}


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'channels_quickask_cards.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    yield


async def _async(value: Any) -> Any:
    return value


async def _make_session_with_card(user_id: str, agent_id: str, card: dict[str, Any]) -> Session:
    session = Session(agent_id=agent_id, user_id=user_id)
    session.chat = [
        {'role': 'user', 'type': 'text', 'content': 'show sales'},
        {
            'role': 'assistant',
            'name': 'Analyst',
            'type': 'tool_calls',
            'content': '',
            'tool_calls': [{'name': 'Show Card', 'tool_call_id': 'tc_card', 'arguments': {}}],
        },
        {
            'role': 'tool',
            'tool_call_id': 'tc_card',
            'content': f'Showed card "{card["title"]}" (card_id {card["id"]}).',
            'outcome': {
                'status': 'success',
                'text': f'Showed card "{card["title"]}" (card_id {card["id"]}).',
                'card': card,
            },
        },
    ]
    await session.save()
    await claim_new(str(session.id), user_id, agent_id)
    return session


async def _make_channel(
    *,
    user_id: str,
    chat_id: str,
    peer_id: str,
    session_id: str = '',
    bot_token: str = '123:abc',
) -> ChatChannel:
    row = ChatChannel(
        user_id=user_id,
        kind='telegram',
        bot_token=bot_token,
        chat_id=chat_id,
        peer_id=peer_id,
        link_code='',
        session_id=session_id,
    )
    await row.save()
    return await ChatChannel.get(row.id)


class RecordingSession:
    def __init__(self, session_id: str):
        self.id = session_id
        self.chat: list[dict[str, Any]] = []
        self.prompts: list[str] = []

    async def __call__(self, text, agent, *, output, **kwargs):
        self.prompts.append(text)
        await output({'type': 'generate', 'content': 'Handled button.'})

    async def save(self):
        return None


# --- Durable channel card lookup ---------------------------------------------


async def test_card_press_succeeds_after_cache_clear_and_repopulates_cache(db, monkeypatch):
    card = normalize(SAMPLE_CARD_SPEC)
    session = await _make_session_with_card('u1', 'a1', card)
    channel = await _make_channel(user_id='u1', chat_id='c1', peer_id='p1', session_id=str(session.id))

    transport = FakeTransport()
    service = ChannelService(transport_factory=lambda _c: transport)
    service._transports[channel.id] = transport
    service._connected.add(channel.id)

    rec_session = RecordingSession(str(session.id))
    service._agent = lambda _c: _async(SimpleNamespace(name='Analyst', id='a1'))
    service._session = lambda _c, _a: _async(rec_session)

    # Send card (populates in-memory cache), then clear cache to simulate engine restart.
    await service._send_card(channel, 'c1', card, buttons=True)
    assert (channel.id, card['id']) in service._cards

    service._cards.clear()
    assert (channel.id, card['id']) not in service._cards

    # Button press should recover card from SessionMessage, run the turn, and re-populate cache.
    await service._on_button(channel.id, ButtonPress('c1', 'p1', f'cd:{card["id"]}:0', '1'))
    await service._turns[channel.id]

    assert transport.acks[-1] == 'You pressed Email to team.'
    expected_msg = button_message(card, buttons_of(card)[0])
    assert rec_session.prompts[-1] == expected_msg
    assert service._cards.get((channel.id, card['id'])) == (str(session.id), card)

    # Subsequent lookup must hit the re-populated in-memory cache without querying SessionMessage.
    async def fail_db(*args, **kwargs):
        raise AssertionError('SessionMessage.find_many should not be called on cache hit')

    monkeypatch.setattr(SessionMessage, 'find_many', fail_db)
    cached = await service._find_card(channel, card['id'])
    assert cached == card
    await asyncio.sleep(0)


async def test_card_press_recovers_after_cache_eviction_and_caps_200_entries(db):
    card = normalize(SAMPLE_CARD_SPEC)
    session = await _make_session_with_card('u1', 'a1', card)
    channel = await _make_channel(user_id='u1', chat_id='c1', peer_id='p1', session_id=str(session.id))

    transport = FakeTransport()
    service = ChannelService(transport_factory=lambda _c: transport)
    service._transports[channel.id] = transport
    service._connected.add(channel.id)

    service._remember_card(channel, card['id'], card)
    for i in range(205):
        other = normalize({'title': f'Card {i}', 'buttons': [{'label': 'Go', 'action': f'go_{i}'}]})
        service._remember_card(channel, other['id'], other)

    assert len(service._cards) == 200
    assert (channel.id, card['id']) not in service._cards

    recovered = await service._find_card(channel, card['id'])
    assert recovered == card
    assert (channel.id, card['id']) in service._cards
    assert len(service._cards) == 200


async def test_card_press_rejects_card_from_another_channel_or_user(db):
    card_a = normalize(SAMPLE_CARD_SPEC)
    card_b = normalize({'title': 'Other card', 'buttons': [{'label': 'Run', 'action': 'run'}]})

    session_a = await _make_session_with_card('u1', 'a1', card_a)
    session_b = await _make_session_with_card('u1', 'a1', card_b)
    session_c = await _make_session_with_card('u2', 'a2', card_b)

    channel_a = await _make_channel(
        user_id='u1', chat_id='c1', peer_id='p1', session_id=str(session_a.id), bot_token='1:a'
    )
    channel_b_same_user = await _make_channel(
        user_id='u1', chat_id='c2', peer_id='p2', session_id=str(session_b.id), bot_token='2:b'
    )
    channel_c_other_user = await _make_channel(
        user_id='u2', chat_id='c3', peer_id='p3', session_id=str(session_c.id), bot_token='3:c'
    )
    # Misconfigured/forged channel belonging to u2 pointing at u1's session_id.
    channel_forged_session = await _make_channel(
        user_id='u2', chat_id='c4', peer_id='p4', session_id=str(session_a.id), bot_token='4:d'
    )
    channel_no_session = await _make_channel(
        user_id='u1', chat_id='c5', peer_id='p5', session_id='', bot_token='5:e'
    )

    service = ChannelService(transport_factory=lambda _c: FakeTransport())
    for ch in (channel_a, channel_b_same_user, channel_c_other_user, channel_forged_session, channel_no_session):
        t = FakeTransport()
        service._transports[ch.id] = t
        service._connected.add(ch.id)

    # Populate cache via channel_a first: cross-channel access must fail even while hot in memory.
    await service._send_card(channel_a, 'c1', card_a, buttons=True)
    assert (channel_a.id, card_a['id']) in service._cards

    for foreign in (channel_b_same_user, channel_c_other_user, channel_forged_session, channel_no_session):
        outcome = await service._card_press(foreign, card_a['id'], '0')
        assert outcome == 'This card has expired. Send a message instead.'
        assert foreign.id not in service._turns

    # Clear cache (simulated restart): cross-channel and cross-user lookups must still fail.
    service._cards.clear()
    for foreign in (channel_b_same_user, channel_c_other_user, channel_forged_session, channel_no_session):
        assert await service._find_card(foreign, card_a['id']) is None
        outcome = await service._card_press(foreign, card_a['id'], '0')
        assert outcome == 'This card has expired. Send a message instead.'
        assert foreign.id not in service._turns
    assert all(cid != card_a['id'] for _ch, cid in service._cards)


async def test_find_card_refreshes_session_id_from_db_when_channel_copy_is_stale(db):
    card = normalize(SAMPLE_CARD_SPEC)
    session = await _make_session_with_card('u1', 'a1', card)
    channel = await _make_channel(user_id='u1', chat_id='c1', peer_id='p1', session_id=str(session.id))

    stale_channel = channel.model_copy(update={'session_id': ''})
    service = ChannelService(transport_factory=lambda _c: FakeTransport())

    found = await service._find_card(stale_channel, card['id'])
    assert found == card
    assert service._cards.get((channel.id, card['id'])) == (str(session.id), card)


async def test_find_card_fails_closed_on_db_errors_and_missing_ownership(db, monkeypatch):
    # SEC-3 / BE-7: DB exceptions, empty user_id, missing ownership, and empty channel/session ids fail closed.
    from cognitrix.session_ownership import SessionOwnership

    card = normalize(SAMPLE_CARD_SPEC)
    session = await _make_session_with_card('u1', 'a1', card)
    channel = await _make_channel(user_id='u1', chat_id='c1', peer_id='p1', session_id=str(session.id))
    service = ChannelService(transport_factory=lambda _c: FakeTransport())

    # Never cache when channel_id or session_id is empty.
    service._remember_card(channel.model_copy(update={'id': ''}), card['id'], card)
    service._remember_card(channel.model_copy(update={'session_id': ''}), card['id'], card)
    assert service._cards == {}

    # Empty channel user_id fails closed.
    assert await service._find_card(channel.model_copy(update={'user_id': ''}), card['id']) is None

    # DB error during SessionOwnership.find_one fails closed.
    async def boom(*_a, **_k):
        raise RuntimeError('db down')

    monkeypatch.setattr(SessionOwnership, 'find_one', boom)
    assert await service._find_card(channel, card['id']) is None
    monkeypatch.undo()

    # DB error during Session.get_metadata fails closed.
    monkeypatch.setattr(Session, 'get_metadata', boom)
    assert await service._find_card(channel, card['id']) is None
    monkeypatch.undo()

    # Unbound legacy session without a matching non-empty user_id fails closed.
    orphan = Session(agent_id='a1', user_id='')
    orphan.chat = list(session.chat)
    await orphan.save()
    ch_orphan = await _make_channel(
        user_id='u1', chat_id='c9', peer_id='p9', session_id=str(orphan.id), bot_token='9:z'
    )
    assert await service._find_card(ch_orphan, card['id']) is None


async def test_new_and_agent_commands_evict_cached_channel_cards(db):
    # SEC-3 / BE-7: /new and /agent commands must evict cached cards for that channel only.
    card_a = normalize(SAMPLE_CARD_SPEC)
    card_b = normalize({'title': 'Channel B', 'buttons': [{'label': 'Go', 'action': 'go'}]})
    s_a = await _make_session_with_card('u1', 'a1', card_a)
    s_b = await _make_session_with_card('u1', 'a1', card_b)

    ch_a = await _make_channel(user_id='u1', chat_id='c1', peer_id='p1', session_id=str(s_a.id), bot_token='1:a')
    ch_b = await _make_channel(user_id='u1', chat_id='c2', peer_id='p2', session_id=str(s_b.id), bot_token='2:b')

    service = ChannelService(transport_factory=lambda _c: FakeTransport())
    service._transports[ch_a.id] = FakeTransport()
    service._transports[ch_b.id] = FakeTransport()
    agent1 = SimpleNamespace(name='Alpha', id='a1')
    agent2 = SimpleNamespace(name='Beta', id='a2')
    service._agent = lambda _c: _async(agent1)
    service._agents = lambda _u: _async([agent1, agent2])

    await service._send_card(ch_a, 'c1', card_a, buttons=True)
    await service._send_card(ch_b, 'c2', card_b, buttons=True)
    assert (ch_a.id, card_a['id']) in service._cards
    assert (ch_b.id, card_b['id']) in service._cards

    # /new evicts only ch_a's cached cards.
    await service._command(ch_a, 'new', '')
    assert (ch_a.id, card_a['id']) not in service._cards
    assert (ch_b.id, card_b['id']) in service._cards

    # After /new, pressing the old card fails (reloaded channel has session_id == '').
    fresh_a = await ChatChannel.get(ch_a.id)
    assert await service._card_press(fresh_a, card_a['id'], '0') == 'This card has expired. Send a message instead.'

    # Re-seed ch_a and verify /agent evicts only ch_a's cached cards.
    await ChatChannel.update_one({'id': ch_a.id}, {'session_id': str(s_a.id)})
    ch_a_refreshed = await ChatChannel.get(ch_a.id)
    await service._send_card(ch_a_refreshed, 'c1', card_a, buttons=True)
    assert (ch_a.id, card_a['id']) in service._cards

    await service._command(ch_a_refreshed, 'agent', 'Beta')
    assert (ch_a.id, card_a['id']) not in service._cards
    assert (ch_b.id, card_b['id']) in service._cards


async def test_card_press_passes_evaluated_state_and_derived_to_button_message(db):
    # BE-12(5): channel button press passes evaluated state + derived to button_message for includeState.
    v2_card = normalize({
        'version': 2,
        'title': 'Order',
        'state': {'price': 25, 'qty': 4},
        'derived': {'total': 'price * qty'},
        'children': [
            {
                'type': 'Actions',
                'buttons': [
                    {
                        'label': 'Confirm order',
                        'action': 'confirm_order',
                        'includeState': ['qty', 'total'],
                    },
                ],
            },
        ],
    })
    session = await _make_session_with_card('u1', 'a1', v2_card)
    channel = await _make_channel(user_id='u1', chat_id='c1', peer_id='p1', session_id=str(session.id))

    transport = FakeTransport()
    service = ChannelService(transport_factory=lambda _c: transport)
    service._transports[channel.id] = transport
    service._connected.add(channel.id)

    rec_session = RecordingSession(str(session.id))
    service._agent = lambda _c: _async(SimpleNamespace(name='Sales', id='a1'))
    service._session = lambda _c, _a: _async(rec_session)

    await service._on_button(channel.id, ButtonPress('c1', 'p1', f'cd:{v2_card["id"]}:0', '1'))
    await service._turns[channel.id]

    assert transport.acks[-1] == 'You pressed Confirm order.'
    assert rec_session.prompts[-1] == (
        '[Pressed "Confirm order" on card "Order" (action: confirm_order, state: {"qty":4,"total":100})]'
    )


# --- Quick Ask card & card_delta forwarding ----------------------------------


async def test_quick_ask_forwards_card_tool_and_card_delta_events_preserving_ui_action_and_chunk():
    card = normalize(SAMPLE_CARD_SPEC)
    emitted: list[tuple[str, dict[str, Any]]] = []
    first_token_calls = 0

    async def fake_emit(event: str, data: dict[str, Any]) -> None:
        emitted.append((event, data))

    def on_first_token() -> None:
        nonlocal first_token_calls
        first_token_calls += 1

    class FakeSession:
        id = 'qa-card-session-1'
        chat: list[dict[str, Any]] = []

        async def __call__(self, message, agent, *, output, **kwargs):
            await output({
                'type': 'ui_action',
                'action': 'open_stage',
                'payload': {'target': {'kind': 'settings'}},
            })
            # Show Card started (no outcome/card yet, matched by tool_name)
            await output({
                'type': 'tool',
                'status': 'started',
                'tool_name': 'Show Card',
                'tool_call_id': 'tc_show_1',
                'params': '{}',
            })
            # Streaming card_delta
            await output({
                'type': 'card_delta',
                'card_id': card['id'],
                'op': 'append_block',
                'block': {'type': 'text', 'text': 'Streaming...'},
            })
            # Show Card completed with outcome.card (exact sessions/base.py shape)
            await output({
                'type': 'tool',
                'status': 'completed',
                'tool_name': 'Show Card',
                'tool_call_id': 'tc_show_1',
                'result': 'Showed card "Weekly sales"',
                'outcome': {'status': 'success', 'text': 'Showed card "Weekly sales"', 'card': card},
                'artifacts': [],
            })
            # Tool event carrying top-level card
            await output({
                'type': 'tool',
                'status': 'completed',
                'tool_name': 'render_widget',
                'tool_call_id': 'tc_top_card',
                'card': card,
            })
            # Non-show_card tool carrying outcome.card
            await output({
                'type': 'tool',
                'status': 'completed',
                'tool_name': 'fetch_summary',
                'tool_call_id': 'tc_outcome_card',
                'outcome': {'status': 'success', 'text': 'Summary', 'card': card},
            })
            # Snake_case show_card call
            await output({
                'type': 'tool',
                'status': 'started',
                'tool_name': 'show_card',
                'tool_call_id': 'tc_snake',
                'params': '{}',
            })
            # Regular non-card tool events emit lightweight tool_status only (never full 'tool')
            await output({
                'type': 'tool',
                'status': 'started',
                'tool_name': 'web_search',
                'tool_call_id': 'tc_search',
                'params': '{"q": "sales"}',
            })
            await output({
                'type': 'tool',
                'status': 'completed',
                'tool_name': 'web_search',
                'tool_call_id': 'tc_search',
                'result': 'found 3 results',
                'outcome': {'status': 'success', 'text': 'found 3 results'},
                'artifacts': [],
            })
            # Regular text chunk
            await output({'type': 'generate', 'content': 'Here is your summary.'})

        async def save(self):
            return None

    fake_agent = SimpleNamespace(id='agent-1', name='Assistant', llm=None)
    tier, err = await qa._run_full_session_turn(
        session=FakeSession(),
        agent=fake_agent,
        message='show weekly sales',
        tool_context=None,
        emit=fake_emit,
        timeout=10.0,
        on_first_token=on_first_token,
        user_key='u1',
        agent_name='Assistant',
    )

    assert err is None
    assert tier is None
    assert first_token_calls == 1

    non_status = [(ev, data) for ev, data in emitted if ev != 'tool_status']
    tool_statuses = [data for ev, data in emitted if ev == 'tool_status']

    event_types = [ev for ev, _ in non_status]
    assert event_types == ['ui_action', 'tool', 'card_delta', 'tool', 'tool', 'tool', 'tool', 'chunk']

    ui_ev = non_status[0][1]
    assert ui_ev['type'] == 'ui_action'
    assert ui_ev['action'] == 'open_stage'
    assert ui_ev['session_id'] == 'qa-card-session-1'

    started_tool = non_status[1][1]
    assert started_tool['tool_name'] == 'Show Card'
    assert started_tool['status'] == 'started'
    assert started_tool['session_id'] == 'qa-card-session-1'

    delta_ev = non_status[2][1]
    assert delta_ev['type'] == 'card_delta'
    assert delta_ev['card_id'] == card['id']
    assert delta_ev['op'] == 'append_block'
    assert delta_ev['session_id'] == 'qa-card-session-1'

    completed_tool = non_status[3][1]
    assert completed_tool['tool_call_id'] == 'tc_show_1'
    assert completed_tool['outcome']['card'] == card
    assert completed_tool['session_id'] == 'qa-card-session-1'

    top_card_tool = non_status[4][1]
    assert top_card_tool['tool_call_id'] == 'tc_top_card'
    assert top_card_tool['card'] == card
    assert top_card_tool['session_id'] == 'qa-card-session-1'

    outcome_card_tool = non_status[5][1]
    assert outcome_card_tool['tool_call_id'] == 'tc_outcome_card'
    assert outcome_card_tool['outcome']['card'] == card
    assert outcome_card_tool['session_id'] == 'qa-card-session-1'

    snake_tool = non_status[6][1]
    assert snake_tool['tool_call_id'] == 'tc_snake'
    assert snake_tool['tool_name'] == 'show_card'
    assert snake_tool['session_id'] == 'qa-card-session-1'

    # Ensure non-card web_search events were NOT forwarded as full 'tool' payloads
    assert all(data.get('tool_name') != 'web_search' for _, data in non_status)
    # Lightweight tool_status events are emitted for all tools without leaking params/result/outcome
    ws_statuses = [d for d in tool_statuses if d.get('tool_name') == 'web_search']
    assert [(d['status'], d['tool_call_id']) for d in ws_statuses] == [
        ('started', 'tc_search'),
        ('done', 'tc_search'),
    ]
    assert all('params' not in d and 'result' not in d and 'outcome' not in d for d in tool_statuses)

    chunk_ev = non_status[7][1]
    assert chunk_ev == {'content': 'Here is your summary.'}
