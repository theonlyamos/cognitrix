"""Picking a chat's folders on the device it runs on (cognitrix/devices/folders.py,
the /devices/.../folders routes)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_device_sync import _pair, _until, template, two  # noqa: F401 - fixtures

from cognitrix.devices import calls, turns
from cognitrix.devices import service as service_module

pytestmark = pytest.mark.sqlite_only


@pytest.fixture
async def paired(two):  # noqa: F811 - the fixture of that name
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    return sa, sb


@pytest.fixture
def roots(tmp_path, monkeypatch):
    from cognitrix.config import settings

    work = tmp_path / 'work'
    (work / 'site').mkdir(parents=True)
    monkeypatch.setattr(settings, 'tools_root', (tmp_path / 'legacy').resolve())
    monkeypatch.setattr(settings, 'workdir', (tmp_path / 'data').resolve())
    monkeypatch.setenv('COGNITRIX_ALLOWED_FOLDERS', str(work))
    return work.resolve()


def _chat(owner: str, **extra):
    fields = {'id': 'chat-1', 'user_id': owner, 'agent_id': 'agent-1', 'incognito': False, 'public_link_id': None,
              'visitor_key': None, 'runs_on': None, 'turn_on': None, 'turn_at': None, 'run_id': None,
              'project_id': None, 'folders': None}
    chat = SimpleNamespace(**{**fields, **extra})
    chat.scratch_path = lambda: '/nowhere/scratch'
    return chat


async def test_another_devices_folders_are_browsed_and_checked_there(paired, roots, monkeypatch):
    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sb)  # the device answering
    vps = sb.home.identity().id
    listing = await sa.call(vps, 'folders_browse', {'path': str(roots)})
    assert [e['name'] for e in listing['entries']] == ['site']
    picked = await sa.call(vps, 'folders_check', {'path': str(roots / 'site')})
    assert picked['path'] == str(roots / 'site') and picked['access'] == 'write'
    made = await sa.call(vps, 'folders_create', {'parent': str(roots), 'name': 'new'})
    assert (roots / 'new').is_dir() and made['path'] == str(roots / 'new')
    # Outside that device's allowed folders: refused there.
    with pytest.raises(calls.CallError) as outside:
        await sa.call(vps, 'folders_check', {'path': str(roots.parent)})
    assert outside.value.code == 'invalid'


async def test_a_chats_folders_are_read_and_saved_on_the_device_it_runs_on(paired, roots, monkeypatch):
    from cognitrix.agents import access
    from cognitrix.sessions.base import Session

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sb)
    chat = _chat(sb.engine.owner)
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=chat))
    save = AsyncMock()
    monkeypatch.setattr(Session, 'update_one', save)
    agent_default = [{'path': str(roots), 'access': 'write', 'name': 'work', 'primary': True}]
    monkeypatch.setattr(access, 'find_visible_agent', AsyncMock(return_value=SimpleNamespace(folders=agent_default)))
    vps = sb.home.identity().id

    # No folders of its own there yet: what it starts with (its agent's there).
    assert await sa.call(vps, 'chat_folders', {'session_id': 'chat-1'}) == {'folders': None, 'defaults': agent_default}

    out = await sa.call(vps, 'chat_folders', {'session_id': 'chat-1', 'folders': [{'path': str(roots / 'site')}]})
    assert [f['path'] for f in out['folders']] == [str(roots / 'site')] and out['folders'][0]['primary']
    # Only the folders are written: a running turn's save keeps the rest.
    save.assert_awaited_once_with({'id': 'chat-1'}, {'folders': out['folders']})

    with pytest.raises(calls.CallError) as bad:
        await sa.call(vps, 'chat_folders', {'session_id': 'chat-1', 'folders': [{'path': '/etc'}]})
    assert bad.value.code == 'invalid' and save.await_count == 1
    # Someone else's chat on that install: never.
    chat.user_id = 'another-person'
    with pytest.raises(calls.CallError) as refused:
        await sa.call(vps, 'chat_folders', {'session_id': 'chat-1'})
    assert refused.value.code == 'refused'


async def test_a_new_chats_first_turn_brings_folders_picked_on_that_device(paired, roots, monkeypatch):
    from cognitrix import session_ownership
    from cognitrix.agents import access
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sb)
    chat = _chat(sb.engine.owner, runs_on=sb.home.identity().id, computer=None)
    save = AsyncMock()
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=chat))
    monkeypatch.setattr(Session, 'update_one', save)
    monkeypatch.setattr(session_ownership, 'require_active_owned', AsyncMock())
    monkeypatch.setattr(access, 'find_visible_agent', AsyncMock(return_value=SimpleNamespace(id='agent-1', llm=None)))
    seen = []

    class Run:
        running = False
        status = 'complete'
        stop = None
        events = [{'type': 'turn_complete', 'content': ''}]

        async def follow(self):
            yield self.events[-1]

    def run_in_background(owner, agent, session, text, **options):
        seen.append(session.folders)
        return Run()

    monkeypatch.setattr(agent_chats, 'run_in_background', run_in_background)
    monkeypatch.setattr(agent_chats, 'last_reply', lambda session: 'done')
    args = {'session_id': 'chat-1', 'agent_id': 'agent-1', 'history_revision': turns._history_revision(chat),
            'text': 'hi', 'attended': True, 'caller_limit': '', 'computer': None}
    await calls.OPS['chat_turn'](sa.home.identity().id, {**args, 'device_folders': [{'path': str(roots / 'site')}]},
                                 AsyncMock())
    assert [f['path'] for f in seen[0]] == [str(roots / 'site')]
    save.assert_awaited_once()

    # A path that isn't allowed there stops the turn before it runs.
    with pytest.raises(calls.CallError):
        await calls.OPS['chat_turn'](sa.home.identity().id, {**args, 'device_folders': [{'path': '/etc'}]},
                                     AsyncMock())
    assert len(seen) == 1


async def test_the_routes_only_reach_the_device_the_chat_runs_on(paired, monkeypatch):
    from fastapi import HTTPException

    from cognitrix.api.routes import devices, sessions

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    owner = sa.engine.owner
    ctx = SimpleNamespace(user=SimpleNamespace(id=owner))
    vps = sb.home.identity().id
    chat = _chat(owner)
    monkeypatch.setattr(sessions, '_load_authorized_session', AsyncMock(return_value=(None, chat)))
    asked = []

    async def call(device, op, args, **kw):
        asked.append((device, op, args))
        return {'folders': [], 'defaults': None}

    monkeypatch.setattr(sa, 'call', call)

    # Runs here: this install's own folders, not these routes.
    with pytest.raises(HTTPException) as here:
        await devices.get_device_chat_folders('chat-1', ctx)
    assert here.value.status_code == 400

    chat.runs_on = vps
    await devices.put_device_chat_folders('chat-1', devices.ChatFoldersBody(folders=[{'path': '/srv/site'}]), ctx)
    assert asked[-1] == (vps, 'chat_folders', {'session_id': 'chat-1', 'folders': [{'path': '/srv/site'}]})
    await devices.browse_device_folders(vps, '/srv', False, ctx)
    assert asked[-1] == (vps, 'folders_browse', {'path': '/srv', 'hidden': False})

    # Not a device of the group, or this device itself.
    for device in ('someone-else', turns.this_device()):
        with pytest.raises(HTTPException) as missing:
            await devices.check_device_folder(device, devices.FolderPathBody(path='/srv'), ctx)
        assert missing.value.status_code == 404
    # Another person's chat on this install.
    chat.user_id = 'another-person'
    with pytest.raises(HTTPException) as other:
        await devices.get_device_chat_folders('chat-1', ctx)
    assert other.value.status_code == 403


async def test_an_older_device_says_it_needs_an_update(paired, monkeypatch):
    from fastapi import HTTPException

    from cognitrix.api.routes import devices

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    monkeypatch.delitem(calls.OPS, 'folders_browse')
    with pytest.raises(HTTPException) as old:
        await devices.browse_device_folders(sb.home.identity().id, '', False,
                                            SimpleNamespace(user=SimpleNamespace(id=sa.engine.owner)))
    assert old.value.status_code == 409 and 'needs an update' in old.value.detail
