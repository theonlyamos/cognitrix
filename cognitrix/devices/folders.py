"""Working folders on another device of the person's group.

A chat's folders are a device's own setting (they don't sync: a path means
something on one computer only, devices/tables.py). When a chat runs on
another device, its turns there use that device's folders for the chat, so
the chat box shows, browses and changes those, through these calls. Every
path is checked on the device it belongs to, with that device's allowed and
protected folders (common/folders.py).

- ``folders_browse`` / ``folders_check`` / ``folders_create``: the folder
  browser, Add folder and New folder, run on that device;
- ``chat_folders``: read or replace a chat's folders there.

A new chat's first message can carry folders picked this way
(``device_folders`` in turns.forward's options): the device running it
checks them and saves them for the chat, as a new chat's picks are here.
"""
from __future__ import annotations

import asyncio
from typing import Any

from cognitrix.devices.calls import CallError, op

MAX_PATH = 4096


def _text(args: dict[str, Any], key: str, *, limit: int = MAX_PATH) -> str:
    value = args.get(key)
    if value is None:
        return ''
    if not isinstance(value, str) or len(value) > limit:
        raise CallError('invalid', 'That folder path is not valid.')
    return value


def _owner() -> str:
    from cognitrix.devices import turns

    svc = turns.sync()
    if svc is None:
        raise CallError('refused', 'This device is no longer in your device group.')
    return str(svc.engine.owner)


def clean_list(value: Any) -> list[dict[str, Any]]:
    """Picked folders as sent from another device, before they are checked
    here: a short list of {path, access, name, primary}."""
    from cognitrix.common.folders import MAX_FOLDERS

    if not isinstance(value, list) or len(value) > MAX_FOLDERS:
        raise CallError('invalid', 'Too many folders.')
    out = []
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get('path'), str) or len(item['path']) > MAX_PATH:
            raise CallError('invalid', 'That folder list is not valid.')
        out.append({k: item[k] for k in ('path', 'access', 'name', 'primary') if k in item})
    return out


def checked(session: Any, value: Any) -> list[dict[str, Any]]:
    """Folders for ``session`` on this device, checked here."""
    from cognitrix.common.folders import FolderError, folders_to_dicts, normalize_folders

    try:
        return folders_to_dicts(normalize_folders(clean_list(value), scratch=session.scratch_path()))
    except FolderError as exc:
        raise CallError('invalid', str(exc)) from None


async def _defaults(owner: str, session: Any) -> list[dict[str, Any]]:
    """What a chat with no folders of its own starts with on this device:
    its project's folders, else its agent's (Session._turn_folders)."""
    project_id = getattr(session, 'project_id', None)
    if project_id:
        from cognitrix.projects.store import project_of

        project = await project_of(owner, project_id)
        if project is not None and project.folders:
            return [dict(f) for f in project.folders]
    from cognitrix.agents.access import find_visible_agent

    agent = await find_visible_agent(owner, agent_id=str(session.agent_id))
    return [dict(f) for f in (getattr(agent, 'folders', None) or [])] if agent is not None else []


@op('folders_browse')
async def _browse(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.common.folders import FolderError, browse_folder

    _owner()
    path = _text(args, 'path')
    try:
        return await asyncio.to_thread(browse_folder, path or None, hidden=args.get('hidden') is True)
    except FolderError as exc:
        raise CallError('invalid', str(exc)) from None


@op('folders_check')
async def _check(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.common.folders import FolderError, validate_folder

    _owner()
    try:
        return validate_folder(_text(args, 'path'), 'write').to_dict()
    except FolderError as exc:
        raise CallError('invalid', str(exc)) from None


@op('folders_create')
async def _create(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    from cognitrix.common.folders import FolderError, create_folder

    _owner()
    try:
        return await asyncio.to_thread(create_folder, _text(args, 'parent'), _text(args, 'name', limit=200))
    except FolderError as exc:
        raise CallError('invalid', str(exc)) from None


@op('chat_folders')
async def _chat_folders(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    """A chat's folders on this device; with ``folders``, replace them first."""
    from cognitrix.devices import turns
    from cognitrix.sessions.base import Session

    owner = _owner()
    sid = _text(args, 'session_id', limit=64)
    session = await Session.get(sid) if sid else None
    if session is None:
        raise CallError('missing', 'This chat hasn\'t reached that device yet. Try again in a moment.')
    if not turns.can_run_on_device(session):
        raise CallError('refused', 'This chat can\'t run on another device.')
    if 'folders' in args:
        if getattr(session, 'run_id', None):
            raise CallError('refused', 'A task run\'s folders can\'t be changed.')
        folders = checked(session, args['folders'])
        # Only this field: a turn's own save keeps the rest of the chat as it is.
        await Session.update_one({'id': str(session.id)}, {'folders': folders})
        session.folders = folders
    own = session.folders
    return {'folders': own, 'defaults': await _defaults(owner, session) if own is None else None}
