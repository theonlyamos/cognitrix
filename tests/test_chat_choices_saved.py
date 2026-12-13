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
