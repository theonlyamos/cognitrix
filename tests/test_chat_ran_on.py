"""Where a chat's last turn ran (Session.ran_on), for the chat list's device chip.

- A turn records the place it runs from what it resolved: a paired PC, else
  the sandbox, else the device-group device the chat is pinned to, else
  this server.
- It is written on its own: a stale copy of the chat saved later keeps it.
- The chat list and summaries carry it; chats from before it stay null.
"""
from __future__ import annotations

import contextlib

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


async def test_a_turn_on_a_pinned_group_device_records_that_device(db, quiet_llm, monkeypatch):
    from cognitrix.devices import turns as device_turns

    @contextlib.asynccontextmanager
    async def hold(session):
        # The device running the turn holds the chat (turn_on) while it runs.
        object.__setattr__(session, 'turn_on', 'mac-1')
        yield

    monkeypatch.setattr(device_turns, 'hold', hold)
    monkeypatch.setattr(device_turns, 'name_of', lambda device: {'mac-1': 'Mac mini'}.get(device, 'another device'))
    session = await _owned(runs_on='mac-1')
    await _turn(session)
    ran = await _stored(session)
    assert (ran['kind'], ran['id'], ran['name']) == ('device', 'mac-1', 'Mac mini')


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
