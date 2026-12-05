"""Manage Paired Computers agent tool (cognitrix/tools/paired.py)."""
from __future__ import annotations

import pytest

from cognitrix.computer.paired import store
from cognitrix.computer.paired.hub import hub
from cognitrix.tools.paired import manage_paired_computers
from cognitrix.tools.utils import ToolExecutionContext, set_execution_context
from tests.test_paired_pc import _paired_pc, _wait, db, server  # noqa: F401  (fixtures)


async def _run(**kw):
    fn = getattr(manage_paired_computers, 'run', None) or getattr(manage_paired_computers, 'func', None) \
        or manage_paired_computers
    return await fn(**kw)


def _text(out):
    return str(getattr(out, 'text', None) or getattr(out, 'content', None) or out)


@pytest.fixture
def as_u1(monkeypatch):
    from cognitrix.tools import access

    monkeypatch.setattr(access, '_person', lambda parent: 'u1')
    monkeypatch.setattr(hub, 'serving', True)
    yield
    set_execution_context(ToolExecutionContext())


async def test_list_rename_and_unpair(server, tmp_path, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.common import addresses
    from cognitrix.computer.paired.connector import load_config

    monkeypatch.setattr(addresses, 'private_url', lambda: 'https://studio.tail1234.ts.net')
    view, connector, shared = await _paired_pc(server, tmp_path)
    try:
        listed = _text(await _run(action='list'))
        assert 'Kofi desktop' in listed and 'online' in listed and str(shared) in listed
        assert ('Server Tailscale private address (only machines on your tailnet): https://studio.tail1234.ts.net'
                in listed.splitlines())

        assert 'Renamed' in _text(await _run(action='rename', computer='kofi desktop', name='Studio PC'))
        assert 'Studio PC' in _text(await _run(action='list'))

        missing = await _run(action='unpair', computer='Nope')
        assert 'No paired computer called Nope' in _text(missing)
        assert 'Unpaired Studio PC' in _text(await _run(action='unpair', computer=view['device_id']))
        assert await store.devices_of('u1') == []
        assert await _wait(lambda: connector.status == 'unpaired')
        assert not load_config().get('token')
    finally:
        await connector.stop()


async def test_pair_steps_never_make_a_code_and_give_the_tailnet_address(db, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.common import addresses

    monkeypatch.setattr(addresses, 'private_url', lambda: 'https://studio.tail1234.ts.net')
    monkeypatch.setattr(addresses, 'configured', lambda: '')
    store._codes.clear()
    text = _text(await _run(action='pair_steps'))
    assert not store._codes  # the code is the person's, made in Settings: it never passes through a chat
    assert 'cognitrix connect https://studio.tail1234.ts.net --code <CODE> --folder ~/work' in text
    assert '/settings/computers' in text and 'mkdir -p' in text and '--read-only --no-commands' in text


async def test_someone_elses_computer_is_not_found(server, tmp_path, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.tools import access

    view, connector, _shared = await _paired_pc(server, tmp_path)
    try:
        monkeypatch.setattr(access, '_person', lambda parent: 'u2')
        assert 'No paired computer' in _text(await _run(action='unpair', computer=view['device_id']))
        assert len(await store.devices_of('u1')) == 1
    finally:
        await connector.stop()


async def test_a_task_worker_goes_through_the_web_process(server, tmp_path, as_u1, monkeypatch):  # noqa: F811
    view, connector, _shared = await _paired_pc(server, tmp_path)
    try:
        monkeypatch.setenv('COGNITRIX_INTERNAL_URL', server.url)
        monkeypatch.setattr(hub, 'serving', False)
        assert 'Kofi desktop' in _text(await _run(action='list'))
    finally:
        await connector.stop()


async def test_unknown_action(db, as_u1):  # noqa: F811
    assert 'Unknown action' in _text(await _run(action='approve_everything'))


def test_only_unpair_and_moving_a_chat_ask():
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    detector = DestructiveOpDetector()
    assert detector.analyze('manage_paired_computers', {'action': 'unpair', 'computer': 'Studio'}).risk_level \
        == RiskLevel.MEDIUM
    for action in ('list', 'pair_steps', 'rename', 'deny_request'):
        assert detector.analyze('manage_paired_computers', {'action': action}).risk_level == RiskLevel.LOW


def _ask(name='Hetzner VM'):
    item, _secret = store.make_request('u1', 'Kofi', login='kofi@example.com', node='vm-1', address='100.64.0.9',
                                       name=name, platform='linux', client='cli')
    return item


@pytest.fixture
def linked(monkeypatch):
    from cognitrix import signins

    async def yes(item):
        return True

    async def not_new(sid):
        return sid == 'sid-new'

    monkeypatch.setattr(store, '_still_linked', yes)
    monkeypatch.setattr(signins, 'new_from_a_code', not_new)
    store._requests.clear()
    yield
    store._requests.clear()


async def test_approving_needs_the_person_on_a_signed_in_device(db, as_u1, linked):  # noqa: F811
    item = _ask()
    listed = _text(await _run(action='list'))
    assert f'request {item.id}' in listed and 'kofi@example.com' in listed

    no_card = await _run(action='approve_request', request_id=item.id)
    assert 'approves this' in _text(no_card) and store._requests[item.id].status == 'pending'
    no_device = await _run(action='approve_request', request_id=item.id, approved=True)
    assert 'sign in again' in _text(no_device) and store._requests[item.id].status == 'pending'
    too_new = await _run(action='approve_request', request_id=item.id, approved=True, approval_sid='sid-new')
    assert 'less than a day ago' in _text(too_new) and store._requests[item.id].status == 'pending'

    done = await _run(action='approve_request', request_id=item.id, approved=True, approval_sid='sid-1')
    assert 'Approved Hetzner VM' in _text(done)
    assert store._requests[item.id].status == 'approved'
    assert store._requests[item.id].approved_by_sid == 'sid-1'


async def test_declining_a_request(db, as_u1, linked):  # noqa: F811
    item = _ask()
    assert 'Declined Hetzner VM' in _text(await _run(action='deny_request', request_id=item.id))
    assert store.requests_of('u1') == []


def test_approving_always_asks_a_person():
    from types import SimpleNamespace

    from cognitrix.safety.approval_gate import ALWAYS_ASK_CATEGORIES
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel
    from cognitrix.safety.permissions import needs_person

    tool = SimpleNamespace(name='Manage Paired Computers', internal_params=['approved', 'approval_sid', 'parent'])
    assert needs_person((tool,), {'action': 'approve_request', 'request_id': 'x'})
    assert not needs_person((tool,), {'action': 'list'})
    risk = DestructiveOpDetector().analyze('manage_paired_computers', {'action': 'approve_request'})
    assert risk.risk_level == RiskLevel.HIGH and 'paired_approve' in risk.categories
    assert 'paired_approve' in ALWAYS_ASK_CATEGORIES
    assert {'approved', 'approval_sid'} <= set(manage_paired_computers.internal_params)


async def test_a_card_answer_carries_the_device():
    import asyncio

    from cognitrix.safety import approval_gate

    loop = asyncio.get_running_loop()
    future = loop.create_future()
    approval_gate._WEB_PENDING['r1'] = {'future': future, 'user_key': 'u1'}
    try:
        assert approval_gate.resolve_web_approval('r1', True, user_key='u1', sid='sid-1')
        assert (await future).sid == 'sid-1'
    finally:
        approval_gate._WEB_PENDING.pop('r1', None)


async def _chat(user='u1'):
    from cognitrix.sessions.base import Session

    session = Session(agent_id='a1', user_id=user)
    await session.save()
    return session


async def test_use_switches_this_chat_like_the_chip(db, as_u1):  # noqa: F811
    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.sessions.base import Session
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    device = PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h')
    await device.save()
    chat = await _chat()
    set_execution_context(ToolExecutionContext(session_id=str(chat.id), user_id='u1'))
    out = _text(await _run(action='use', computer='hetzner vm'))
    assert 'works on Hetzner VM from its next turn' in out
    assert (await Session.get(str(chat.id))).computer == str(device.id)
    assert 'usual computer again' in _text(await _run(action='use', computer='sandbox'))
    assert (await Session.get(str(chat.id))).computer is None
    assert 'No paired computer' in _text(await _run(action='use', computer='Nope'))


async def test_start_chat_on_a_paired_computer(db, as_u1, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tools import chats
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    device = PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h')
    await device.save()
    chat = await _chat()
    set_execution_context(ToolExecutionContext(session_id=str(chat.id), user_id='u1'))
    monkeypatch.setattr(chats, '_who', lambda: 'u1')
    sent = []
    monkeypatch.setattr(agent_chats, 'send_turn', lambda *a, **k: sent.append(a))
    me = SimpleNamespace(id='a1', name='Assistant')
    fn = getattr(chats.start_chat, 'run', None) or chats.start_chat

    out = _text(await fn(message='Check disk space', computer='Hetzner VM', parent=me))
    assert 'on Hetzner VM' in out and sent
    started = sent[0][2]
    assert (await Session.get(str(started.id))).computer == str(device.id)

    bad = _text(await fn(message='x', computer='Nope', parent=me))
    assert 'No paired computer called Nope' in bad and len(sent) == 1

    browser = PairedDevice(user_id='u1', name='Work Chrome', platform='chrome', client='browser', token_hash='h2')
    await browser.save()
    not_a_pc = _text(await fn(message='x', computer='Work Chrome', parent=me))
    assert 'linked browser, not a computer' in not_a_pc and len(sent) == 1


async def test_start_chat_keeps_the_projects_limits(db, as_u1, monkeypatch):  # noqa: F811
    """A chat in a project starts its child in that project, so the PC folder limits carry over."""
    from types import SimpleNamespace

    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tools import chats
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    device = PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h')
    await device.save()
    chat = await _chat()
    await Session.update_one({'id': str(chat.id)}, {'project_id': 'p1'})
    set_execution_context(ToolExecutionContext(session_id=str(chat.id), user_id='u1'))
    monkeypatch.setattr(chats, '_who', lambda: 'u1')
    sent = []
    monkeypatch.setattr(agent_chats, 'send_turn', lambda *a, **k: sent.append(a))
    saves = []
    real_save = Session.save

    async def counted(self, *a, **k):
        saves.append(self.computer)
        return await real_save(self, *a, **k)

    monkeypatch.setattr(Session, 'save', counted)
    fn = getattr(chats.start_chat, 'run', None) or chats.start_chat
    await fn(message='Check disk space', computer='Hetzner VM', parent=SimpleNamespace(id='a1', name='A'))
    child = await Session.get(str(sent[0][2].id))
    assert child.project_id == 'p1' and child.computer == str(device.id)
    assert saves == [str(device.id)]  # one save, with the computer already on it


@pytest.mark.parametrize('origin', ['channel:c1', 'email:e1', 'shared-chat:s1', 'public:l1'])
async def test_outside_surfaces_cannot_manage_computers(db, as_u1, origin):  # noqa: F811
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    token = web_turn_ctx.set({'origin': origin})
    try:
        for action in ('list', 'unpair', 'use', 'approve_request'):
            out = await _run(action=action, computer='Hetzner VM')
            assert 'own chats in the Cognitrix app' in _text(out)
        assert DestructiveOpDetector().analyze('manage_paired_computers', {'action': 'unpair', 'computer': 'X'}) \
            .risk_level == RiskLevel.LOW  # refused outright: no card to answer
    finally:
        web_turn_ctx.reset(token)


async def test_an_api_key_cannot_manage_computers_even_from_a_worker(db, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.computer.paired import relay

    sent = []

    async def send(*a, **k):
        sent.append(a)
        return {'ok': True, 'code': '', 'text': 'done'}

    monkeypatch.setattr(relay, 'send', send)
    monkeypatch.setattr(hub, 'serving', False)
    set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='k1', task_id='t1'))
    out = await _run(action='unpair', computer='Hetzner VM')
    assert 'API key' in _text(out) and not sent


async def test_the_terminal_and_editors_send_approvals_to_settings(db, as_u1, linked):  # noqa: F811
    from types import SimpleNamespace

    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.safety.permissions import needs_person

    item = _ask()
    tool = SimpleNamespace(name='Manage Paired Computers', internal_params=['approved', 'approval_sid', 'parent'])
    for origin in ('terminal', 'editor'):
        token = web_turn_ctx.set({'origin': origin})
        try:
            assert not needs_person((tool,), {'action': 'approve_request', 'request_id': item.id})
            out = _text(await _run(action='approve_request', request_id=item.id, approved=True, approval_sid='sid-1'))
            assert '/settings/computers' in out and store._requests[item.id].status == 'pending'
            assert 'Hetzner VM' in _text(await _run(action='list'))  # the rest still works there
        finally:
            web_turn_ctx.reset(token)


def test_the_approval_card_names_the_computer_asking(linked):
    from cognitrix.tools.paired import risk_details

    item = _ask()
    set_execution_context(ToolExecutionContext(user_id='u1'))
    try:
        text = risk_details({'action': 'approve_request', 'request_id': item.id})
    finally:
        set_execution_context(ToolExecutionContext())
    assert '"Hetzner VM"' in text and 'vm-1' in text and 'kofi@example.com' in text


async def test_a_worker_lists_from_the_database_when_the_web_app_is_down(db, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.computer.paired import relay
    from cognitrix.models.paired_device import PairedDevice

    async def down(*a, **k):
        return None

    await PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h').save()
    monkeypatch.setattr(relay, 'send', down)
    monkeypatch.setattr(hub, 'serving', False)
    listed = _text(await _run(action='list'))
    assert 'Hetzner VM' in listed and "Couldn't reach the web app" in listed
    assert 'Renamed' in _text(await _run(action='rename', computer='Hetzner VM', name='VM'))
    assert "Couldn't reach the web app" in _text(await _run(action='unpair', computer='VM'))


def test_moving_a_chat_and_start_chat_on_a_computer_ask():
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    detector = DestructiveOpDetector()
    assert detector.analyze('manage_paired_computers', {'action': 'use', 'computer': 'Hetzner VM'}).risk_level \
        == RiskLevel.MEDIUM
    assert detector.analyze('manage_paired_computers', {'action': 'use', 'computer': 'sandbox'}).risk_level \
        == RiskLevel.LOW
    assert detector.analyze('start_chat', {'message': 'x', 'computer': 'Hetzner VM'}).risk_level == RiskLevel.MEDIUM
    assert detector.analyze('start_chat', {'message': 'x'}).risk_level == RiskLevel.LOW


def test_auto_approve_everything_never_answers_a_pairing_approval():
    from cognitrix.safety import auto_approve_all

    assert 'paired_approve' in auto_approve_all.NEVER_CATEGORIES


async def test_use_survives_the_turns_own_save(db, as_u1):  # noqa: F811
    """The running turn saves its own copy of the chat whole when it ends: the switch must be on it too."""
    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.sessions.base import Session, live_session
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    device = PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h')
    await device.save()
    chat = await _chat()
    running = await Session.get(str(chat.id))  # the turn's own copy
    token = live_session.set(running)
    try:
        set_execution_context(ToolExecutionContext(session_id=str(chat.id), user_id='u1'))
        await _run(action='use', computer='Hetzner VM')
    finally:
        live_session.reset(token)
    assert running.computer == str(device.id)
    await running.save()  # what the turn does at its end
    assert (await Session.get(str(chat.id))).computer == str(device.id)


async def test_a_task_run_cannot_approve_and_is_told_why(db, as_u1, linked):  # noqa: F811
    from types import SimpleNamespace

    from cognitrix.safety.permissions import needs_person
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    item = _ask()
    set_execution_context(ToolExecutionContext(user_id='u1', task_id='t1'))
    tool = SimpleNamespace(name='Manage Paired Computers', internal_params=['approved', 'approval_sid', 'parent'])
    assert not needs_person((tool,), {'action': 'approve_request', 'request_id': item.id})
    out = _text(await _run(action='approve_request', request_id=item.id, approved=True, approval_sid='sid-1'))
    assert "can't be let in from here" in out and store._requests[item.id].status == 'pending'


async def test_a_yes_without_a_device_says_to_sign_in_again(db, as_u1, linked):  # noqa: F811
    item = _ask()
    out = _text(await _run(action='approve_request', request_id=item.id, approved=True))
    assert 'sign in again' in out and 'Settings, Computers' in out


async def test_the_web_process_notes_its_relay_address_on_its_first_request(tmp_path, monkeypatch):
    import httpx

    from cognitrix.api.main import RelayAddress
    from cognitrix.computer.paired import relay
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.delenv('COGNITRIX_INTERNAL_URL', raising=False)

    async def ok(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})

    assert relay.address() == ''
    transport = httpx.ASGITransport(app=RelayAddress(ok))
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:8123') as http:
        await http.get('/')
    assert relay.address() == 'http://127.0.0.1:8123'


async def test_a_chat_started_from_a_chat_app_keeps_its_limits(db, as_u1, monkeypatch):  # noqa: F811
    """A channel turn can't manage computers, nor can a chat it starts, in any of that chat's later turns."""
    from types import SimpleNamespace

    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.tools import chats
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    chat = await _chat()
    set_execution_context(ToolExecutionContext(session_id=str(chat.id), user_id='u1'))
    monkeypatch.setattr(chats, '_who', lambda: 'u1')
    sent = []
    monkeypatch.setattr(agent_chats, 'send_turn', lambda *a, **k: sent.append(a))
    fn = getattr(chats.start_chat, 'run', None) or chats.start_chat
    token = web_turn_ctx.set({'origin': 'channel:c1'})
    try:
        await fn(message='List the computers', parent=SimpleNamespace(id='a1', name='A'))
    finally:
        web_turn_ctx.reset(token)
    child = await Session.get(str(sent[0][2].id))
    assert child.caller_limit == 'channel:c1'

    # The background runner puts the limit back in every turn it runs there.
    seen = []

    class FakeChat:
        id = child.id
        caller_limit = child.caller_limit
        chat: list = []
        last_turn_error = None

        async def __call__(self, *a, **k):
            seen.append(dict(web_turn_ctx.get(None) or {}))
            seen.append(_text(await _run(action='list')))

    agent_chats.run_in_background('u1', SimpleNamespace(id='a1', name='A'), FakeChat(), 'go')
    assert await _wait(lambda: len(seen) == 2)
    assert seen[0]['caller_limit'] == 'channel:c1'
    assert 'own chats in the Cognitrix app' in seen[1]

    # The person driving the chat in their own app has no such limit.
    assert 'paired computer' in _text(await _run(action='list')).lower()


async def test_an_api_key_turn_marks_the_chats_it_starts(db, as_u1):  # noqa: F811
    from types import SimpleNamespace

    from cognitrix.sessions import agent_chats

    set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='k1'))
    child = await agent_chats.create_chat('u1', SimpleNamespace(id='a1'), {'agent_id': 'a1'})
    assert child.caller_limit == 'api_key:k1'


async def test_a_switch_from_the_terminal_lands_on_its_own_copy(db, as_u1, monkeypatch):  # noqa: F811
    """A terminal or editor turn runs in its own process and saves its copy whole: the relayed switch goes on it."""
    from cognitrix.computer.paired import relay
    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.sessions.base import Session, live_session

    device = PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h')
    await device.save()
    chat = await _chat()

    async def web_process(op, payload, timeout=30):
        # The web process, elsewhere: it has no live copy of this chat.
        token = live_session.set(None)
        try:
            from cognitrix.tools.paired import serve
            return await serve(payload)
        finally:
            live_session.reset(token)

    monkeypatch.setattr(relay, 'send', web_process)
    monkeypatch.setattr(hub, 'serving', False)
    running = await Session.get(str(chat.id))  # the terminal's own copy
    token = live_session.set(running)
    try:
        set_execution_context(ToolExecutionContext(session_id=str(chat.id), user_id='u1'))
        assert 'works on Hetzner VM' in _text(await _run(action='use', computer='Hetzner VM'))
    finally:
        live_session.reset(token)
    assert running.computer == str(device.id)
    await running.save()  # the terminal's checkpoint
    assert (await Session.get(str(chat.id))).computer == str(device.id)


async def test_use_is_refused_in_a_team_chat(db, as_u1):  # noqa: F811
    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.sessions.base import Session

    await PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h').save()
    team = Session(agent_id='a1', user_id='u1', team_id='t1', group_chat=True)
    await team.save()
    set_execution_context(ToolExecutionContext(session_id=str(team.id), user_id='u1'))
    out = _text(await _run(action='use', computer='Hetzner VM'))
    assert "team chat's computer can't be changed" in out
    assert 'Use Start Chat' in out and 'chat box' not in out
    assert (await Session.get(str(team.id))).computer is None


async def test_use_switches_an_individual_agent_chat_with_a_team_id(db, as_u1):  # noqa: F811
    from cognitrix.models.paired_device import PairedDevice
    from cognitrix.sessions.base import Session

    device = PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h')
    await device.save()
    chat = Session(agent_id='a1', team_id='t1', user_id='u1')
    await chat.save()
    set_execution_context(ToolExecutionContext(session_id=str(chat.id), user_id='u1'))
    assert 'works on Hetzner VM' in _text(await _run(action='use', computer='Hetzner VM'))
    assert (await Session.get(str(chat.id))).computer == str(device.id)


def test_the_card_only_describes_the_callers_own_request(linked):
    from cognitrix.tools.paired import risk_details

    item = _ask()
    set_execution_context(ToolExecutionContext(user_id='u2'))
    try:
        text = risk_details({'action': 'approve_request', 'request_id': item.id})
    finally:
        set_execution_context(ToolExecutionContext())
    assert 'Hetzner VM' not in text and 'kofi@example.com' not in text and item.id in text


async def test_a_pairing_approval_needs_its_card_on_a_signed_in_device(monkeypatch):
    """A notification only offers Deny, and a yes from it (or any answer with no device) leaves the card open."""
    import asyncio

    from cognitrix.safety import approval_alerts
    from cognitrix.safety.approval_gate import _WEB_PENDING, resolve_web_approval

    future = asyncio.get_running_loop().create_future()
    _WEB_PENDING['r1'] = {'future': future, 'user_key': 'u1', 'needs_device': True}
    try:
        assert not resolve_web_approval('r1', approved=True, user_key='u1')
        assert not future.done()
        monkeypatch.setattr(approval_alerts, 'read_action_token',
                            lambda token: {'kind': 'chat', 'id': 'r1', 'user_key': 'u1', 'run_id': ''})

        async def active(key):
            return True

        monkeypatch.setattr(approval_alerts, '_account_active', active)
        monkeypatch.setattr(approval_alerts, 'still_pending', lambda rid: True)
        assert await approval_alerts.answer_with_token('t' * 30, True) == 'needs_device'
        assert not future.done()
        actions = approval_alerts.push_actions('chat', 'r1', 'u1', deny_only=True)['actions']
        assert [a['action'] for a in actions] == ['deny']
        assert resolve_web_approval('r1', approved=True, user_key='u1', sid='sid-1')
        assert future.result().approved and future.result().sid == 'sid-1'
    finally:
        _WEB_PENDING.pop('r1', None)


async def test_the_database_fallback_does_not_say_offline(db, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.computer.paired import relay
    from cognitrix.models.paired_device import PairedDevice

    async def down(*a, **k):
        return None

    await PairedDevice(user_id='u1', name='Hetzner VM', platform='linux', token_hash='h').save()
    monkeypatch.setattr(relay, 'send', down)
    monkeypatch.setattr(hub, 'serving', False)
    listed = _text(await _run(action='list'))
    assert 'online or not unknown here' in listed and ': offline' not in listed


async def test_pair_steps_tell_a_service_to_use_the_token_file(db, as_u1):  # noqa: F811
    assert 'COGNITRIX_PAIRED_KEYCHAIN=0' in _text(await _run(action='pair_steps'))


async def test_the_relay_only_port_answers_only_the_relay(monkeypatch):
    import httpx

    from cognitrix.computer.paired import relay

    seen = []

    async def app(scope, receive, send):
        seen.append(scope['path'])
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'{}'})

    transport = httpx.ASGITransport(app=relay.only_relay(app))
    async with httpx.AsyncClient(transport=transport, base_url='http://web:8001') as http:
        assert (await http.post(relay.PATH, content=b'{}')).status_code == 200
        assert (await http.get('/api/v1/sessions')).status_code == 404
        assert (await http.get(relay.PATH)).status_code == 404
    assert seen == [relay.PATH]
    monkeypatch.setenv('COGNITRIX_RELAY_PORT', '8001')
    assert relay.relay_port() == 8001
    monkeypatch.setenv('COGNITRIX_RELAY_PORT', 'nope')
    assert relay.relay_port() is None
