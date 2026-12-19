"""Where a chat's last turn ran (Session.ran_on), for the chat list's device chip.

- A turn records the place it runs from what it resolved: a paired PC, else
  the sandbox, else this device when the install is in a device group
  (pinned or not), else this server.
- A group device's turn also records its platform, role and form.
- The list shows a device whose role is 'server' as the server (no chip),
  from every device; a row with no role falls back to the device answering
  the list. The synced row keeps the device id, the mapping happens when
  the list is read.
- It is written on its own: a stale copy of the chat saved later keeps it,
  in the chat and in the chat list row.
- The chat list and summaries carry it; chats from before it stay null.
"""
from __future__ import annotations

import pytest

import cognitrix.agents  # noqa: F401  (attaches call_tools to Agent)
import cognitrix.tools  # noqa: F401  (registers the tools)
from tests.test_session_ownership_routes import _ctx, _initialize_routes_db


def _chat(text):
    return [{'role': 'user', 'type': 'text', 'content': text},
            {'role': 'assistant', 'type': 'text', 'content': 'Sure.'}]


async def _owned(**fields):
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    session = Session(agent_id='a1', user_id='u1', **fields)
    await session.save()
    await claim_new(str(session.id), 'u1', 'a1')
    return session


@pytest.fixture
async def db(tmp_path):
    await _initialize_routes_db(tmp_path)
    yield


def _agent():
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM

    return Agent(name='Ada', llm=LLM(provider='openai', base_url='http://x', api_key='k', model='m'),
                 system_prompt='sys', tools=[], owner_id='u1', permission_level='allow')


@pytest.fixture
def quiet_llm(monkeypatch):
    from cognitrix.utils.llm_response import LLMResponse

    async def fake_generate(llm, prompt, stream=False, tools=None, **kw):
        response = LLMResponse()
        response.add_chunk('done')
        return response

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))


async def _turn(session, interface='web'):
    from cognitrix.tools.utils import ToolExecutionContext

    async def out(*args, **kwargs):
        return None

    await session('hello', _agent(), interface, False, out,
                  tool_context=ToolExecutionContext(user_id='u1', session_id=str(session.id), agent_id='a1'))


async def _stored(session):
    from cognitrix.sessions.base import Session

    return (await Session.get(str(session.id))).ran_on


async def test_a_turn_on_this_server_records_the_server(db, quiet_llm):
    session = await _owned()
    await _turn(session)
    ran = await _stored(session)
    assert ran['kind'] == 'server' and ran['at']


async def test_a_turn_in_the_sandbox_records_the_sandbox(db, quiet_llm, monkeypatch):
    from cognitrix.sessions.base import Session

    monkeypatch.setattr(Session, '_turn_sandbox', lambda self, agent, interface, ctx=None: True)
    session = await _owned(run_in_sandbox=True)
    await _turn(session)
    ran = await _stored(session)
    assert (ran['kind'], ran['id'], ran['name']) == ('sandbox', 'sandbox', 'Sandbox')


async def test_a_turn_on_a_paired_pc_records_the_pc_by_name(db, quiet_llm, monkeypatch):
    from cognitrix.computer.paired import turn as paired_turn

    async def chat_device(session, user_id):
        return {'id': 'pc-1', 'name': 'DESKTOP-97FVSRU', 'folders': []}

    monkeypatch.setattr(paired_turn, 'chat_device', chat_device)
    session = await _owned(computer='pc-1')
    await _turn(session)
    ran = await _stored(session)
    assert (ran['kind'], ran['id'], ran['name']) == ('paired', 'pc-1', 'DESKTOP-97FVSRU')


def _in_group(monkeypatch, me='mac-1'):
    from cognitrix.devices import turns as device_turns

    names = {'mac-1': 'Mac mini', 'hz-1': 'cognitrix-hetzner'}
    monkeypatch.setattr(device_turns, 'this_device', lambda: me)
    monkeypatch.setattr(device_turns, 'name_of', lambda device: names.get(device, 'another device'))


async def test_an_unpinned_turn_on_a_group_device_records_that_device(db, quiet_llm, monkeypatch):
    # A desktop install in Amos's device group: no pin, the turn still runs here.
    _in_group(monkeypatch, 'mac-1')
    session = await _owned()
    await _turn(session)
    ran = await _stored(session)
    assert (ran['kind'], ran['id'], ran['name']) == ('device', 'mac-1', 'Mac mini')


async def test_a_turn_pinned_to_this_device_records_this_device(db, quiet_llm, monkeypatch):
    _in_group(monkeypatch, 'hz-1')
    session = await _owned(runs_on='hz-1')
    await _turn(session)
    ran = await _stored(session)
    assert (ran['kind'], ran['id'], ran['name']) == ('device', 'hz-1', 'cognitrix-hetzner')


async def test_the_list_shows_the_device_answering_it_as_the_server(db, monkeypatch):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.sessions.index import ChatIndex

    here = await _owned(chat=_chat('Ran here'))
    there = await _owned(chat=_chat('Ran there'))
    at = '2026-12-19T10:00:00+00:00'
    await here.set_ran_on({'kind': 'device', 'id': 'hz-1', 'name': 'cognitrix-hetzner', 'at': at})
    await there.set_ran_on({'kind': 'device', 'id': 'mac-1', 'name': 'Mac mini', 'at': at})
    _in_group(monkeypatch, 'hz-1')

    listed = {c['id']: c['ran_on'] for c in await routes.all_chats(_ctx('u1'))}
    assert listed[str(here.id)] == {'kind': 'server', 'id': '', 'name': '', 'at': at}
    assert listed[str(there.id)] == {'kind': 'device', 'id': 'mac-1', 'name': 'Mac mini', 'at': at}
    assert routes._session_summary(here)['ran_on']['kind'] == 'server'
    agent_rows = {c['id']: c['ran_on'] for c in await routes._agent_chat_rows('a1', _ctx('u1'))}
    assert agent_rows[str(here.id)]['kind'] == 'server'
    # The synced row keeps the real device: another device maps it its own way.
    row = await ChatIndex.find_one({'session_id': str(here.id)})
    assert row.ran_on['id'] == 'hz-1'
    _in_group(monkeypatch, 'mac-1')
    listed = {c['id']: c['ran_on'] for c in await routes.all_chats(_ctx('u1'))}
    assert listed[str(here.id)]['kind'] == 'device' and listed[str(there.id)]['kind'] == 'server'


async def test_only_the_last_place_is_kept(db, quiet_llm, monkeypatch):
    from cognitrix.sessions.base import Session

    session = await _owned()
    monkeypatch.setattr(Session, '_turn_sandbox', lambda self, agent, interface, ctx=None: True)
    await _turn(session)
    assert (await _stored(session))['kind'] == 'sandbox'
    monkeypatch.setattr(Session, '_turn_sandbox', lambda self, agent, interface, ctx=None: False)
    await _turn(session)
    assert (await _stored(session))['kind'] == 'server'


async def test_a_stale_copy_saved_later_keeps_the_recorded_place(db):
    from cognitrix.sessions.base import Session

    session = await _owned(chat=_chat('Hi'))
    stale = await Session.get(str(session.id))
    await session.set_ran_on({'kind': 'paired', 'id': 'pc-1', 'name': 'PC', 'at': 'now'})
    stale.update_history({'role': 'user', 'type': 'text', 'content': 'More'})
    await stale.save()
    assert (await _stored(session))['id'] == 'pc-1'
    assert stale.ran_on['id'] == 'pc-1'
    from cognitrix.sessions.index import ChatIndex

    row = await ChatIndex.find_one({'session_id': str(session.id)})
    assert row.ran_on is not None and row.ran_on['id'] == 'pc-1'


async def test_a_synced_save_keeps_it_a_dict(db):
    from cognitrix.devices import chat_merge
    from cognitrix.sessions.base import Session

    session = await _owned(chat=_chat('Hi'))
    place = {'kind': 'paired', 'id': 'pc-1', 'name': 'PC', 'at': 'now'}
    await session.set_ran_on(place)
    stale = await Session.get(str(session.id))
    chat_merge.set_active(True)
    try:
        stale.update_history({'role': 'user', 'type': 'text', 'content': 'More'})
        await stale.save()
    finally:
        chat_merge.set_active(False)
    assert stale.ran_on == place


async def test_recording_it_does_not_reload_the_chat(db, monkeypatch):
    from cognitrix.sessions import index as chat_index
    from cognitrix.sessions.base import Session

    session = await _owned(chat=_chat('Hi'))
    before = chat_index.version('u1')

    async def no_reload(*args, **kwargs):
        raise AssertionError('reloaded the chat')

    monkeypatch.setattr(chat_index, 'refresh', no_reload)
    monkeypatch.setattr(Session, 'get', no_reload)
    place = {'kind': 'sandbox', 'id': 'sandbox', 'name': 'Sandbox', 'at': 'now'}
    await session.set_ran_on(place)
    row = await chat_index.ChatIndex.find_one({'session_id': str(session.id)})
    assert row.ran_on == place
    assert chat_index.version('u1') != before


async def test_the_chat_list_and_summaries_carry_it(db):
    from cognitrix.api.routes import sessions as routes

    session = await _owned(chat=_chat('Plan'))
    place = {'kind': 'sandbox', 'id': 'sandbox', 'name': 'Sandbox', 'at': '2026-12-19T10:00:00+00:00'}
    await session.set_ran_on(place)
    listed = await routes.all_chats(_ctx('u1'))
    assert [c['ran_on'] for c in listed] == [place]
    assert routes._session_summary(session)['ran_on'] == place
    assert [c['ran_on'] for c in await routes._agent_chat_rows('a1', _ctx('u1'))] == [place]


async def test_chats_from_before_it_stay_null(db):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.sessions.index import ChatIndex

    old = await _owned(chat=_chat('An older chat'))
    await ChatIndex.delete_many({'session_id': str(old.id)})  # indexed before the field existed
    listed = await routes.all_chats(_ctx('u1'))
    assert [c['ran_on'] for c in listed] == [None]
    assert routes._session_summary(old)['ran_on'] is None


def test_an_unknown_or_garbled_value_reads_as_not_recorded():
    from types import SimpleNamespace

    from cognitrix.sessions.index import ran_on

    assert ran_on(SimpleNamespace(ran_on=None)) is None
    assert ran_on(SimpleNamespace(ran_on='not json')) is None
    assert ran_on(SimpleNamespace(ran_on={'kind': 'moon'})) is None
    assert ran_on(SimpleNamespace(ran_on='{"kind": "server"}')) == {'kind': 'server', 'id': '', 'name': '', 'at': ''}


def _rows(monkeypatch, rows):
    from cognitrix.devices import turns as device_turns

    monkeypatch.setattr(device_turns, 'members', lambda: rows)


async def test_a_group_turn_records_the_devices_platform_role_and_form(db, quiet_llm, monkeypatch):
    _in_group(monkeypatch, 'mac-1')
    _rows(monkeypatch, {'mac-1': {'name': 'Mac mini', 'platform': 'Darwin', 'role': 'desktop', 'form': 'laptop'}})
    session = await _owned()
    await _turn(session)
    ran = await _stored(session)
    assert (ran['kind'], ran['id'], ran['platform'], ran['role'], ran['form']) == (
        'device', 'mac-1', 'Darwin', 'desktop', 'laptop')


async def test_this_device_fills_in_what_its_row_does_not_say_yet(db, quiet_llm, monkeypatch):
    import platform

    from cognitrix.devices import service

    _in_group(monkeypatch, 'hz-1')
    _rows(monkeypatch, {'hz-1': {'name': 'cognitrix-hetzner'}})  # published by an older version
    monkeypatch.delenv('COGNITRIX_DEVICE_ROLE', raising=False)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setattr(service, 'device_form', lambda role=None: 'unknown')
    session = await _owned()
    await _turn(session)
    ran = await _stored(session)
    assert (ran['role'], ran['form'], ran['platform']) == ('server', 'unknown', platform.system())


async def test_a_server_device_is_the_usual_device_seen_from_every_device(db, monkeypatch):
    from cognitrix.api.routes import sessions as routes

    on_server = await _owned(chat=_chat('Ran on the server'))
    on_mac = await _owned(chat=_chat('Ran on the Mac'))
    at = '2026-12-19T10:00:00+00:00'
    await on_server.set_ran_on({'kind': 'device', 'id': 'hz-1', 'name': 'cognitrix-hetzner', 'at': at,
                                'platform': 'Linux', 'role': 'server', 'form': 'unknown'})
    await on_mac.set_ran_on({'kind': 'device', 'id': 'mac-1', 'name': 'Mac mini', 'at': at,
                             'platform': 'Darwin', 'role': 'desktop', 'form': 'laptop'})
    mac = {'kind': 'device', 'id': 'mac-1', 'name': 'Mac mini', 'at': at,
           'platform': 'Darwin', 'role': 'desktop', 'form': 'laptop'}
    server = {'kind': 'server', 'id': '', 'name': '', 'at': at}
    for viewer in ('hz-1', 'mac-1'):
        _in_group(monkeypatch, viewer)
        listed = {c['id']: c['ran_on'] for c in await routes.all_chats(_ctx('u1'))}
        assert listed[str(on_server.id)] == server, viewer
        assert listed[str(on_mac.id)] == mac, viewer
        assert routes._session_summary(on_server)['ran_on'] == server
        assert routes._session_summary(on_mac)['ran_on'] == mac


async def test_a_row_with_no_role_falls_back_to_the_device_answering(db, monkeypatch):
    from cognitrix.api.routes import sessions as routes

    session = await _owned(chat=_chat('From before roles'))
    at = '2026-12-19T10:00:00+00:00'
    await session.set_ran_on({'kind': 'device', 'id': 'mac-1', 'name': 'Mac mini', 'at': at, 'platform': 'Darwin'})
    _in_group(monkeypatch, 'mac-1')
    listed = {c['id']: c['ran_on'] for c in await routes.all_chats(_ctx('u1'))}
    assert listed[str(session.id)] == {'kind': 'server', 'id': '', 'name': '', 'at': at}
    _in_group(monkeypatch, 'hz-1')
    listed = {c['id']: c['ran_on'] for c in await routes.all_chats(_ctx('u1'))}
    assert listed[str(session.id)] == {'kind': 'device', 'id': 'mac-1', 'name': 'Mac mini', 'at': at,
                                       'platform': 'Darwin'}


def test_an_unknown_role_or_form_is_dropped():
    from cognitrix.sessions.index import normalise_ran_on

    place = normalise_ran_on({'kind': 'device', 'id': 'x', 'platform': 'Windows', 'role': 'moon', 'form': 'tablet'})
    assert place == {'kind': 'device', 'id': 'x', 'name': '', 'at': '', 'platform': 'Windows'}


async def test_the_session_routes_show_ran_on_as_the_list_does(db, monkeypatch):
    """GET /sessions, GET /sessions/{id} and POST /sessions return ran_on
    mapped by shown_ran_on, not the raw stored place."""
    import json
    from types import SimpleNamespace

    from cognitrix.api.routes import sessions as routes
    from cognitrix.sessions import index as chat_index

    session = await _owned(chat=_chat('Ran on the server'))
    at = '2026-12-19T10:00:00+00:00'
    await session.set_ran_on({'kind': 'device', 'id': 'hz-1', 'name': 'cognitrix-hetzner', 'at': at,
                              'platform': 'Linux', 'role': 'server', 'form': 'unknown'})
    server = {'kind': 'server', 'id': '', 'name': '', 'at': at}
    _in_group(monkeypatch, 'mac-1')
    assert (await routes.get_session(str(session.id), _ctx('u1')))['ran_on'] == server
    listed = json.loads((await routes.get_all_sessions(_ctx('u1'))).body)
    assert [s['ran_on'] for s in listed] == [server]

    # A new chat has nothing recorded yet; its reply still goes through the mapping.
    seen = []

    def shown(value):
        seen.append(value)
        return {'kind': 'server', 'id': '', 'name': '', 'at': 'shown'}

    monkeypatch.setattr(chat_index, 'shown_ran_on', shown)
    request = SimpleNamespace(state=SimpleNamespace(agent=SimpleNamespace(id='a1')))
    created = await routes.new_session(request, SimpleNamespace(agent_id='a1', team_id=None), _ctx('u1'))
    assert created['ran_on'] == {'kind': 'server', 'id': '', 'name': '', 'at': 'shown'} and seen == [None]


async def test_recording_it_on_a_chat_not_indexed_yet_waits_for_the_next_save(db):
    from cognitrix.sessions import index as chat_index
    from cognitrix.sessions.base import Session

    session = await _owned(chat=_chat('Not in the list yet'))
    await chat_index.ChatIndex.delete_many({'session_id': str(session.id)})
    before = chat_index.version('u1')
    place = {'kind': 'paired', 'id': 'pc-1', 'name': 'PC', 'at': '2026-12-19T10:00:00+00:00'}
    await session.set_ran_on(place)
    # No list row is made and the list version stays put...
    assert await chat_index.ChatIndex.find({'session_id': str(session.id)}) == []
    assert chat_index.version('u1') == before
    # ...but the session row holds it,
    assert (await Session.get(str(session.id))).ran_on == place
    # and the next save writes the list row with it.
    session.update_history({'role': 'user', 'type': 'text', 'content': 'More'})
    await session.save()
    row = await chat_index.ChatIndex.find_one({'session_id': str(session.id)})
    assert row is not None and row.ran_on == place
    assert chat_index.version('u1') != before


_SERVER_PLACE = {'kind': 'device', 'id': 'hz-1', 'name': 'cognitrix-hetzner', 'at': '2026-12-19T10:00:00+00:00',
                 'platform': 'Linux', 'role': 'server', 'form': 'unknown'}
_SHOWN_SERVER = {'kind': 'server', 'id': '', 'name': '', 'at': '2026-12-19T10:00:00+00:00'}


async def test_the_websocket_pushes_show_ran_on_as_the_list_does(db, monkeypatch):
    """The ws session list, single session and list after a delete carry
    ran_on mapped by shown_ran_on, not the raw stored place."""
    from cognitrix.utils import ws
    from tests.test_session_ownership_ws import FakeWebSocket, _manager

    async def no_cleanup(**kwargs):
        return None

    monkeypatch.setattr(ws, 'cleanup_owned_session_resources', no_cleanup, raising=False)
    session = await _owned(chat=_chat('Ran on the server'))
    doomed = await _owned(chat=_chat('Goes away'))
    await session.set_ran_on(_SERVER_PLACE)
    _in_group(monkeypatch, 'mac-1')
    socket = FakeWebSocket(
        {'type': 'sessions', 'action': 'list'},
        {'type': 'sessions', 'action': 'get', 'agent_id': 'a1', 'session_id': str(session.id)},
        {'type': 'sessions', 'action': 'delete', 'session_id': str(doomed.id)},
    )
    await _manager('a1').websocket_endpoint(socket, 'u1')
    sent = [m for m in socket.sent if m.get('type') == 'sessions']
    listed, single, after_delete = sent[0], sent[1], sent[-1]
    assert [s['ran_on'] for s in listed['content'] if s['id'] == session.id] == [_SHOWN_SERVER]
    assert single['content']['id'] == session.id and single['content']['ran_on'] == _SHOWN_SERVER
    assert after_delete['action'] == 'delete'
    assert [s['ran_on'] for s in after_delete['content']] == [_SHOWN_SERVER]


async def test_the_sse_session_list_shows_ran_on_as_the_list_does(db, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from cognitrix.utils import sse

    class Request:
        async def is_disconnected(self):
            return False

    session = await _owned(chat=_chat('Ran on the server'))
    await session.set_ran_on(_SERVER_PLACE)
    _in_group(monkeypatch, 'mac-1')
    manager = sse.SSEManager(SimpleNamespace(id='a1', name='Ada', llm=None))
    manager.user_key, manager.stream_id = 'u1', 'ran-on-test'
    await manager.action_queue.put({'type': 'sessions', 'action': 'list'})
    response = await manager.sse_endpoint(Request())
    try:
        event = await asyncio.wait_for(anext(response.body_iterator), timeout=5)
    finally:
        await response.body_iterator.aclose()
    data = json.loads(event['data'])
    assert data['type'] == 'sessions'
    assert [s['ran_on'] for s in data['content']] == [_SHOWN_SERVER]


async def test_the_sse_session_get_shows_ran_on_as_the_list_does(db, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from cognitrix.utils import sse

    class Request:
        async def is_disconnected(self):
            return False

    session = await _owned(chat=_chat('Ran on the server'))
    await session.set_ran_on(_SERVER_PLACE)
    _in_group(monkeypatch, 'mac-1')
    agent = SimpleNamespace(id='a1', name='Ada', llm=None)

    async def get_agent(agent_id):
        return agent if agent_id == 'a1' else None

    monkeypatch.setattr(sse.Agent, 'get', get_agent)
    manager = sse.SSEManager(agent)
    manager.user_key, manager.stream_id = 'u1', 'ran-on-get-test'
    await manager.action_queue.put({'type': 'sessions', 'action': 'get', 'agent_id': 'a1'})
    response = await manager.sse_endpoint(Request())
    try:
        event = await asyncio.wait_for(anext(response.body_iterator), timeout=5)
    finally:
        await response.body_iterator.aclose()
    data = json.loads(event['data'])
    assert (data['type'], data['action']) == ('sessions', 'get')
    assert isinstance(data['content'], dict)
    assert data['content']['id'] == str(session.id)
    assert data['content']['ran_on'] == _SHOWN_SERVER
