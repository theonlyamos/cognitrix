"""A chat keeps the computer, sandbox and folders picked for it: a turn that
loaded the chat earlier doesn't put the old ones back when it saves."""
import pytest

from cognitrix.devices import chat_merge


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'choices.db'))
    await _ensure_schema()
    yield tmp_path


@pytest.fixture(params=[False, True], ids=['alone', 'device-group'])
def merge(request, monkeypatch):
    monkeypatch.setattr(chat_merge, 'active', lambda: request.param)
    return request.param


async def _chat():
    from cognitrix.sessions.base import Session

    session = Session(agent_id='a1', user_id='u1', chat=[{'role': 'User', 'type': 'text', 'content': 'hi'}])
    await session.save()
    return session


async def test_a_turn_keeps_a_computer_picked_while_it_ran(db, merge):
    from cognitrix.sessions.base import Session

    session = await _chat()
    turn = await Session.get(session.id)  # the running turn's own copy
    # The person picks another computer, sandbox and folder meanwhile.
    folders = [{'path': '/work', 'access': 'write', 'name': 'work', 'primary': True}]
    await Session.update_one({'id': str(session.id)},
                             {'computer': 'pc-1', 'run_in_sandbox': False, 'folders': folders})
    turn.chat = [*turn.chat, {'role': 'Assistant', 'type': 'text', 'content': 'hello'}]
    await turn.save()
    # The turn goes on with what it had...
    assert turn.computer is None
    await turn.save()

    stored = await Session.get(session.id)
    assert stored.computer == 'pc-1'
    assert stored.run_in_sandbox is False
    assert stored.folders == folders
    assert len(stored.chat) == 2


async def test_a_turn_that_changes_its_computer_saves_it(db, merge):
    from cognitrix.sessions.base import Session

    session = await _chat()
    turn = await Session.get(session.id)
    turn.computer = 'pc-2'
    turn.run_in_sandbox = True
    await turn.save()
    stored = await Session.get(session.id)
    assert stored.computer == 'pc-2'
    assert stored.run_in_sandbox is True
    # Set back later in the same turn: saved too.
    turn.computer = None
    await turn.save()
    assert (await Session.get(session.id)).computer is None


async def test_a_new_chats_picks_are_saved_before_its_turn(db):
    from cognitrix.sessions.base import Session

    session = await _chat()
    session.computer = 'pc-3'
    session.run_in_sandbox = False
    await session.save_choices()
    stored = await Session.get(session.id)
    assert stored.computer == 'pc-3'
    assert stored.run_in_sandbox is False
    # Nothing changed since: nothing to write.
    await Session.update_one({'id': str(session.id)}, {'computer': 'pc-4'})
    await session.save_choices()
    assert (await Session.get(session.id)).computer == 'pc-4'


async def test_saves_keep_one_document_per_chat(db, merge):
    from cognitrix.sessions.base import Session

    session = await _chat()
    session.chat = [*session.chat, {'role': 'Assistant', 'type': 'text', 'content': 'hello'}]
    await session.save()
    await session.save()
    rows = await Session.find({})
    assert [str(r.id) for r in rows] == [str(session.id)]
    assert len((await Session.get(session.id)).chat) == 2


async def test_a_new_chat_keeps_its_project_with_its_computer(db):
    from cognitrix.sessions.base import Session

    session = await _chat()
    session.project_id = 'p1'
    session.computer = 'pc-1'
    await session.save_choices('project_id', 'project_team')
    stored = await Session.get(session.id)
    assert (stored.computer, stored.project_id) == ('pc-1', 'p1')


async def test_a_browser_switch_keeps_the_new_browsers_sites(db, merge):
    from cognitrix.browser.act import without_sites
    from cognitrix.sessions.base import Session

    session = await _chat()
    await Session.update_one({'id': str(session.id)},
                             {'computer': 'browser-a', 'granted_access': {'sites': ['a.example'], 'tools': ['t1']}})
    turn = await Session.get(session.id)
    # The person moves the chat to browser B: A's sites go, B gets its own.
    await Session.update_one({'id': str(session.id)}, {
        'computer': 'browser-b',
        'granted_access': {**without_sites(turn.granted_access), 'sites': ['b.example'], 'apps': ['app1']}})
    turn.granted_access = {**turn.granted_access, 'tools': ['t1', 't2']}  # Request Access in the turn
    await turn.save()
    stored = await Session.get(session.id)
    assert stored.computer == 'browser-b'
    assert stored.granted_access['sites'] == ['b.example']
    assert stored.granted_access['tools'] == ['t1', 't2']
    assert stored.granted_access['apps'] == ['app1']


async def test_an_agents_switch_then_the_persons_pick(db, merge):
    from cognitrix.sessions.base import Session, live_session
    from cognitrix.tools.paired import _apply_to_live

    session = await _chat()
    await Session.update_one({'id': str(session.id)}, {'computer': 'pc-1'})
    turn = await Session.get(session.id)
    token = live_session.set(turn)
    try:
        # Manage Paired Computers 'use' sandbox: stored and put on the turn's copy.
        await Session.update_one({'id': str(session.id)}, {'computer': None})
        _apply_to_live(str(session.id), {'computer': None})
    finally:
        live_session.reset(token)
    await Session.update_one({'id': str(session.id)}, {'computer': 'pc-2'})  # the person, later
    await turn.save()
    assert (await Session.get(session.id)).computer == 'pc-2'


async def test_an_agents_sandbox_switch_is_kept_once(db):
    from cognitrix.common import sandbox_work as sw
    from cognitrix.sessions.base import Session

    session = await _chat()
    await Session.update_one({'id': str(session.id)}, {'run_in_sandbox': True})
    turn = await Session.get(session.id)
    sw.set_chat_switch(session.id, False)  # Switch Computer For Code: the person's computer
    await turn._keep_sandbox_switch()  # the turn ends
    await turn.save()
    assert (await Session.get(session.id)).run_in_sandbox is False
    # The person turns the sandbox back on; the next turn uses that.
    await Session.update_one({'id': str(session.id)}, {'run_in_sandbox': True})
    nxt = await Session.get(session.id)
    assert sw.take_chat_switch(session.id) is None
    assert nxt.run_in_sandbox is True


async def test_the_persons_pick_beats_a_switch_in_a_running_turn(db):
    from cognitrix.common import sandbox_work as sw
    from cognitrix.sessions.base import Session

    session = await _chat()
    turn = await Session.get(session.id)
    sw.set_chat_switch(session.id, False)
    assert sw.chat_switch(session.id) is False  # the running turn goes on as switched
    await Session.update_one({'id': str(session.id)}, {'run_in_sandbox': True})
    sw.supersede_chat_switch(session.id)  # the person picked (PUT /computer/sandbox/chats)
    await turn._keep_sandbox_switch()
    await turn.save()
    assert (await Session.get(session.id)).run_in_sandbox is True


async def test_first_turn_default_folders_dont_replace_a_pick(db, merge, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.sessions.base import Session

    session = await _chat()
    turn = await Session.get(session.id)
    agent = SimpleNamespace(folders=[{'path': str(tmp_path), 'access': 'write', 'name': 'agent', 'primary': True}])
    turn._turn_folders(agent, 'web')
    assert turn.folders
    await turn._save_default_folders()
    assert (await Session.get(session.id)).folders == turn.folders
    picked = [{'path': str(tmp_path / 'x'), 'access': 'write', 'name': 'x', 'primary': True}]
    await Session.update_one({'id': str(session.id)}, {'folders': picked})
    await turn.save()
    assert (await Session.get(session.id)).folders == picked


async def test_default_folders_never_written_over_a_pick_made_first(db, tmp_path):
    from types import SimpleNamespace

    from cognitrix.sessions.base import Session

    session = await _chat()
    turn = await Session.get(session.id)
    picked = [{'path': str(tmp_path / 'x'), 'access': 'write', 'name': 'x', 'primary': True}]
    await Session.update_one({'id': str(session.id)}, {'folders': picked})
    turn._turn_folders(SimpleNamespace(folders=[]), 'web')
    await turn._save_default_folders()
    await turn.save()
    assert (await Session.get(session.id)).folders == picked


async def test_settings_routes_save_only_their_field(db, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.api.routes import computer_sandbox
    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.sessions.base import Session

    session = await _chat()
    stale = await Session.get(session.id)  # the route's copy, loaded first

    async def load(_sid, _ctx, **_k):
        return None, stale

    monkeypatch.setattr(session_routes, '_load_authorized_session', load)
    turn = await Session.get(session.id)
    turn.chat = [*turn.chat, {'role': 'Assistant', 'type': 'text', 'content': 'hello'}]
    await turn.save()  # the reply lands before the route saves
    ctx = SimpleNamespace(user=SimpleNamespace(id='u1'))
    try:
        await computer_sandbox.put_chat_sandbox(str(session.id), computer_sandbox.ChatSandboxBody(run_in_sandbox=False),
                                                ctx=ctx)
    except Exception:  # noqa: BLE001 - only the stored chat matters here (the view may need more)
        pass
    stored = await Session.get(session.id)
    assert stored.run_in_sandbox is False
    assert len(stored.chat) == 2
