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


async def test_pair_code_gives_the_command_with_the_tailnet_address(db, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.common import addresses

    monkeypatch.setattr(addresses, 'private_url', lambda: 'https://studio.tail1234.ts.net')
    monkeypatch.setattr(addresses, 'configured', lambda: '')
    text = _text(await _run(action='pair_code'))
    code = next(c for c in store._codes.values() if c.user_id == 'u1').code
    assert f'cognitrix connect https://studio.tail1234.ts.net --code {code} --folder' in text
    assert store.code_status('u1', code)['status'] == 'waiting'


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


def test_only_unpair_asks():
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    detector = DestructiveOpDetector()
    assert detector.analyze('manage_paired_computers', {'action': 'unpair', 'computer': 'Studio'}).risk_level \
        == RiskLevel.MEDIUM
    for action in ('list', 'pair_code', 'rename', 'deny_request'):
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
    assert 'not signed in to Cognitrix' in _text(no_device) and store._requests[item.id].status == 'pending'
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
