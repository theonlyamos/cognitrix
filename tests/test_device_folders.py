"""Picking a chat's folders on the device it runs on (cognitrix/devices/folders.py,
the /devices/.../folders routes)."""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_device_sync import _pair, _session, _until, pair, template, two  # noqa: F401 - fixtures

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
    chat.saved_folders = []

    async def set_folders(folders):
        chat.saved_folders.append(folders)
        chat.folders = folders

    chat.set_folders = set_folders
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
    agent_default = [{'path': str(roots), 'access': 'write', 'name': 'work', 'primary': True}]
    monkeypatch.setattr(access, 'find_visible_agent', AsyncMock(return_value=SimpleNamespace(folders=agent_default)))
    vps = sb.home.identity().id

    # No folders of its own there yet: what it starts with (its agent's there).
    assert await sa.call(vps, 'chat_folders', {'session_id': 'chat-1'}) == {'folders': None, 'defaults': agent_default}

    out = await sa.call(vps, 'chat_folders', {'session_id': 'chat-1', 'folders': [{'path': str(roots / 'site')}]})
    assert [f['path'] for f in out['folders']] == [str(roots / 'site')] and out['folders'][0]['primary']
    # Saved on its own (Session.set_folders): a running turn's save keeps it.
    assert chat.saved_folders == [out['folders']]

    with pytest.raises(calls.CallError) as bad:
        await sa.call(vps, 'chat_folders', {'session_id': 'chat-1', 'folders': [{'path': '/etc'}]})
    assert bad.value.code == 'invalid' and len(chat.saved_folders) == 1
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
    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=chat))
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
    assert chat.saved_folders == [seen[0]]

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

    def body(folders, device=vps):
        return devices.ChatFoldersBody(folders=folders, device=device)

    monkeypatch.setattr(sa, 'call', call)

    # Runs here: this install's own folders, not these routes.
    with pytest.raises(HTTPException) as here:
        await devices.get_device_chat_folders('chat-1', vps, ctx)
    assert here.value.status_code == 400

    chat.runs_on = vps
    out = await devices.put_device_chat_folders('chat-1', body([{'path': '/srv/site'}]), ctx)
    assert asked[-1] == (vps, 'chat_folders', {'session_id': 'chat-1', 'folders': [{'path': '/srv/site'}]})
    assert out['device'] == vps
    # The picker showed another device than the chat runs on now: nothing reaches either.
    calls_before = len(asked)
    with pytest.raises(HTTPException) as moved:
        await devices.put_device_chat_folders('chat-1', body([], device='device-a'), ctx)
    assert moved.value.status_code == 409 and len(asked) == calls_before
    with pytest.raises(HTTPException) as moved_read:
        await devices.get_device_chat_folders('chat-1', 'device-a', ctx)
    assert moved_read.value.status_code == 409 and len(asked) == calls_before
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
        await devices.get_device_chat_folders('chat-1', vps, ctx)
    assert other.value.status_code == 403
    # Another person signed in on this install: a refusal, not a server error, and no call.
    calls_before = len(asked)
    stranger = SimpleNamespace(user=SimpleNamespace(id='someone-else'))
    monkeypatch.setattr(type(sa), '_check_owner', lambda self, user_id: (_ for _ in ()).throw(
        service_module.DeviceError("This device's group belongs to another person on it.", 403)))
    for attempt in (lambda: devices.browse_device_folders(vps, '', False, stranger),
                    lambda: devices.check_device_folder(vps, devices.FolderPathBody(path='/srv'), stranger),
                    lambda: devices.create_device_folder(vps, devices.NewFolderBody(parent='/srv', name='x'), stranger)):
        with pytest.raises(HTTPException) as denied:
            await attempt()
        assert denied.value.status_code == 403
    assert len(asked) == calls_before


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


async def test_an_older_device_refuses_a_turn_with_picked_folders(paired, monkeypatch):
    """A device whose turn handler predates picked folders never runs the turn in other folders."""
    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    ran = []

    async def old_turn(peer, args, send):
        ran.append(args)
        return {'type': 'turn_complete', 'content': ''}

    for name in ('chat_turn', 'chat_turn_media'):
        monkeypatch.setitem(calls.OPS, name, old_turn)
    for name in ('chat_turn_folders', 'chat_turn_media_folders'):
        monkeypatch.delitem(calls.OPS, name)
    vps = sb.home.identity().id
    chat = _chat(sa.engine.owner, runs_on=vps, chat=[])
    chat.save = AsyncMock()
    terminal = await turns.forward(vps, chat, 'hi', AsyncMock(), {'device_folders': []})
    assert terminal['type'] == 'error' and 'needs an update before it can use folders' in terminal['content']
    assert ran == []
    # Without picked folders the old handler still runs the turn.
    terminal = await turns.forward(vps, chat, 'hi', AsyncMock(), {})
    assert terminal['type'] == 'turn_complete' and len(ran) == 1


async def test_a_new_chat_previews_its_defaults_as_its_turn_would(paired, roots, monkeypatch):
    from cognitrix.agents import access
    from cognitrix.projects import store

    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sb)
    agent_folder = [{'path': str(roots / 'site'), 'access': 'write', 'name': 'site', 'primary': True}]
    project_folder = [{'path': str(roots), 'access': 'write', 'name': 'work', 'primary': True}]
    monkeypatch.setattr(access, 'find_visible_agent', AsyncMock(return_value=SimpleNamespace(folders=agent_folder)))
    project = SimpleNamespace(id='p1', user_id=sb.engine.owner, archived=False, folders=project_folder, name='Site',
                              instructions='', agents=[], knowledge=[], computer='', pc_folders=[],
                              use_account_memory=False)
    monkeypatch.setattr(store, 'project_of', AsyncMock(return_value=project))
    vps = sb.home.identity().id
    ask = {'agent_id': 'agent-1', 'project_id': 'p1'}
    assert (await sa.call(vps, 'folders_defaults', ask))['defaults'] == project_folder
    # An archived project isn't used by the turn, so not by the preview either.
    project.archived = True
    assert (await sa.call(vps, 'folders_defaults', ask))['defaults'] == agent_folder
    assert (await sa.call(vps, 'folders_defaults', {'agent_id': 'agent-1'}))['defaults'] == agent_folder


async def test_a_turn_save_keeps_folders_changed_meanwhile(pair, roots, monkeypatch):  # noqa: F811
    """A turn running from an older copy of the chat saves its reply without
    putting back a folder removed (or changed) while it ran; a folder the
    turn itself adds (an approved request) is still saved."""
    from odbms import DBMS

    from cognitrix.devices import chat_merge
    from cognitrix.sessions.base import Session

    device, _ = pair
    sid = str(uuid.uuid4())
    _session(device, sid, [], agent_id=device.add_agent('Helper'), datetime='2026-12-13 09:00')
    await DBMS.initialize_async('sqlite', database=str(device.path))
    chat_merge.set_active(True)
    try:
        site = {'path': str(roots / 'site'), 'access': 'write', 'name': 'site', 'primary': True}
        first = await Session.get(sid)
        await first.set_folders([site])
        running = await Session.get(sid)  # the turn's copy
        assert running.folders == [site]
        editor = await Session.get(sid)  # the folder picker, another window or device
        await editor.set_folders([])
        running.chat.append({'role': 'assistant', 'content': 'done'})
        await running.save()
        saved = await Session.get(sid)
        assert saved.folders == [] and saved.chat[-1]['content'] == 'done'
        # The copy that set them (a new chat's first turn, turns._chat_turn) doesn't put them back either.
        first.chat.append({'role': 'assistant', 'content': 'first turn done'})
        await first.save()
        assert (await Session.get(sid)).folders == []
        # The turn's own change (an approved folder request) still goes in.
        (roots / 'docs').mkdir()
        docs = {'path': str(roots / 'docs'), 'access': 'write', 'name': 'docs', 'primary': False}
        running.folders = [site, docs]
        await running.save()
        assert (await Session.get(sid)).folders == [site, docs]
    finally:
        chat_merge.set_active(False)
