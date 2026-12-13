"""Manage Paired Computers: the computers the person's agents can work on
(cognitrix/computer/paired), the same list as Settings > Computers.

A computer is one of the person's own devices that lends itself (a device of
their group, cognitrix/devices/computer.py, with a ``dev:`` id) or a linked
browser. New computers join with ``cognitrix pair`` or Settings › Devices.

One tool, one ``action``:

- ``list``: each computer (online or not, folders, what it allows), this
  server's addresses, and the person's device group.
- ``pair_steps``: how to add a new computer: join it to the device group with
  ``cognitrix pair`` (the person types the code; the agent never sees it),
  then lend it on that device.
- ``rename``: a new name for a linked browser.
- ``unpair``: unlink a browser; it is told and forgets its token. The
  approval policy asks first (``destructive_ops``).
- ``use``: work on a computer in this chat from its next turn, like the
  computer chip in the chat box (``computer='sandbox'`` goes back). To work on a
  computer straight away, Start Chat takes a ``computer`` too: that chat works
  there with the usual shell and file tools, and reports back.

Who may: the person themselves, in their own chats. A call made with an API
key (which can be limited to less than the whole account), or from a chat
app, email, a shared chat or a public link, or in a chat one of those started
(``safety/caller_limits.py``), is refused before anything runs (``refusal``).
Task runs can't move a chat (``use``).

Live connections live in the web process. A task worker sends the call there
over the signed relay (``serve``).
"""
from __future__ import annotations

from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome

PAIRED_TOOL_CATEGORY = 'computers'
TOOL_NAME = 'manage_paired_computers'
ACTIONS = ('list', 'pair_steps', 'rename', 'unpair', 'use')
SETTINGS_LINK = '/settings/computers'
SANDBOX = ('', 'sandbox', 'none', 'default')
RISK_CATEGORY = 'paired_computer'


def _person(parent: Any) -> str | None:
    from cognitrix.tools.access import _person as person_of

    return person_of(parent)


def server_addresses() -> list[tuple[str, str]]:
    """Where a computer can reach this server: [(label, url)], the tailnet one first."""
    from cognitrix.common import addresses

    out: list[tuple[str, str]] = []
    try:
        private = addresses.private_url()
    except Exception:
        private = ''
    if private:
        out.append(('Tailscale private address (only machines on your tailnet)', private))
    try:
        public = addresses.configured()
    except Exception:
        public = ''
    if public and public != private:
        out.append(('public address', public))
    return out


def _address_lines() -> list[str]:
    found = server_addresses()
    if not found:
        return ["This server's address: not set here. Ask the person for the address they open Cognitrix at "
                '(Settings, Tailscale shows the private address once it is on).']
    return [f'Server {label}: {url}' for label, url in found]


def _when(stamp: Any) -> str:
    text = str(stamp or '').strip()
    return text[:16].replace('T', ' ') if text else 'never'


def _describe(device: dict[str, Any], live: bool = True) -> str:
    """One computer as the list shows it. ``live`` False: only the database was read (a worker that
    can't reach the web process), so whether it is online isn't known."""
    kind = 'browser' if device.get('client') == 'browser' else (device.get('platform') or 'computer')
    if device.get('group'):
        # One of the person's own devices, lending itself: what it shares is set on that device.
        kind = f"{kind}, one of the person's own devices"
    state = 'online' if device.get('online') else f"offline (last seen {_when(device.get('last_seen_at'))})"
    if device.get('online') and device.get('paused'):
        state = 'online, agents paused there'
    if not live:
        state = f"online or not unknown here (last seen {_when(device.get('last_seen_at'))})"
    folders = ', '.join(f"{f.get('path')}{'' if f.get('writable', True) else ' (read only)'}"
                        for f in device.get('folders') or []) or 'none'
    powers = ', '.join(device.get('powers') or []) or 'nothing'
    tailnet = f", tailnet machine {device['tailnet_node']}" if device.get('tailnet_node') else ''
    line = f"- {device.get('name')} [id {device.get('id')}] ({kind}{tailnet}): {state}. Allows: {powers}."
    if device.get('client') == 'browser':
        sites = ', '.join(device.get('sites') or []) or ('any site' if device.get('any_site') else 'no sites')
        return f'{line} Sites: {sites}.'
    return f'{line} Folders: {folders}.'


async def _find(user_id: str, which: str):
    """The person's computer by id or name (case ignored)."""
    from cognitrix.computer.paired.store import device_of, devices_of

    which = str(which or '').strip()
    if not which:
        return None, 'Say which computer: its name or id from the list action.'
    device = await device_of(user_id, which)
    if device is not None:
        return device, ''
    named = [d for d in await devices_of(user_id) if str(d.name or '').strip().lower() == which.lower()]
    if len(named) == 1:
        return named[0], ''
    if named:
        return None, f'Several computers are called {which}. Use the id from the list action.'
    return None, f'No computer called {which}. The list action shows them.'


async def pick_computer(user_id: str, which: str):
    """A computer a chat can work on with shell and file tools: (device, '') or (None, why not).

    A linked browser isn't one: it has tabs, not folders or a shell."""
    from cognitrix.computer.paired import is_browser

    device, why = await _find(user_id, which)
    if device is None:
        return None, why
    if is_browser(device):
        return None, (f'{device.name} is a linked browser, not a computer: it has no folders or shell. Work in its '
                      'tabs with the browser tools instead (the person picks it in the chat box).')
    return device, ''


def refusal(action: str) -> dict[str, Any] | None:
    """Why this call may not manage the person's computers at all, or None.

    Checked before anything runs, here or over the relay, and by the approval
    policy so a refused call shows no card."""
    from cognitrix.tools.utils import current_execution_context

    def no(code: str, text: str) -> dict[str, Any]:
        return {'ok': False, 'code': code, 'text': text, 'denied': True}

    action = str(action or '').strip().lower()
    from cognitrix.safety.caller_limits import API_KEY
    from cognitrix.safety.caller_limits import of_turn as caller_limit
    limit = caller_limit(current_execution_context())
    if limit.startswith(API_KEY):
        return no('api_key', "Paired computers can't be managed with an API key: a key can be limited to part of the "
                             'account, and this reaches every computer on it. The person can do it in the Cognitrix '
                             'app or website.')
    if limit:
        return no('outside', "Paired computers can only be managed from the person's own chats in the Cognitrix app "
                             'or website, not from a chat app, email, a shared chat or a public link, nor from a '
                             'chat one of those started.')
    if action == 'use' and _in_task_run():
        return no('task_run', "A task run's computer can't be changed. Start Chat with a computer instead.")
    return None


async def perform(user_id: str, action: str, computer: str = '', name: str = '',
                  session_id: str = '', live: bool = True) -> dict[str, Any]:
    """Do it in this (web) process: {ok, code, text}. ``live`` False: a worker reading only the database."""
    from cognitrix.computer.paired import store

    def fail(code: str, text: str) -> dict[str, Any]:
        return {'ok': False, 'code': code, 'text': text}

    if not user_id:
        return fail('no_person', "There's no person in this chat whose computers these would be.")
    action = str(action or '').strip().lower()

    if action == 'list':
        devices = [store.view(d) for d in await store.devices_of(user_id)]
        lines = [f'{len(devices)} computer(s):' if devices else 'No computers yet.']
        lines += [_describe(d, live) for d in devices]
        lines += _address_lines()
        lines += await _group_lines(user_id)
        return {'ok': True, 'code': '', 'text': '\n'.join(lines)}

    if action == 'pair_steps':
        return {'ok': True, 'code': '', 'text': pair_steps()}

    if action == 'rename':
        device, why = await _find(user_id, computer)
        if device is None:
            return fail('not_found', why)
        old = device.name
        try:
            await store.rename_device(user_id, device.id, name)
        except store.PairingError as exc:
            return fail(exc.code, exc.message)
        return {'ok': True, 'code': '', 'text': f'Renamed {old} to {str(name).strip()[:80]}.'}

    if action == 'unpair':
        device, why = await _find(user_id, computer)
        if device is None:
            return fail('not_found', why)
        try:
            await store.unpair_device(user_id, device.id, actor='agent')
        except store.PairingError as exc:
            return fail(exc.code, exc.message)
        return {'ok': True, 'code': '', 'text': f'Unlinked {device.name}. It was told and forgot its token.'}

    if action == 'use':
        return await _use(user_id, session_id, computer)

    return fail('bad_action', f"Unknown action {action!r}. Use one of: {', '.join(ACTIONS)}.")


def _apply_to_live(session_id: str, fields: dict[str, Any]) -> None:
    """Put changed chat fields on the running turn's own copy of that chat, in this process."""
    from cognitrix.sessions.base import live_session

    live = live_session.get()
    if live is None or not session_id or str(getattr(live, 'id', '')) != str(session_id):
        return
    for key in ('computer', 'granted_access'):
        if key in fields:
            setattr(live, key, fields[key])
    # Already stored: the turn's own saves leave it, so a later pick by the person stays.
    mark = getattr(live, 'mark_saved', None)
    if callable(mark) and 'computer' in fields:
        mark('computer')


def pair_steps() -> str:
    """How the person adds a new computer. The code itself stays with them: it lets a
    device into their group, so it never passes through a chat."""
    lines = [
        '1. Install Cognitrix on the new computer (the desktop app, or `pip install cognitrix` / '
        '`uv tool install cognitrix` on a VM or server), start it once and sign up. A Linux machine '
        'without Python, such as a cloud VM with no screen, can use the engine download from the release '
        '(cognitrix-engine-<version>-linux-<x86_64|aarch64>.tar.gz) or the desktop app\'s .deb/.rpm: commands are '
        'then cognitrix-engine pair and cognitrix-engine engine --host <address> --port 8000 (in the package, '
        '/usr/lib/Cognitrix/engine/cognitrix-engine). Give --host a private address of the machine, such as its '
        "Tailscale one, never 0.0.0.0 on a machine the internet can reach: its web page would be open to anyone.",
        '2. The person shows a pairing code on a device already in their group: Settings, Devices, Show a pairing '
        'code (or `cognitrix pair` in a terminal there). They keep the code to themselves: you never need it.',
        '3. On the new computer the person runs `cognitrix pair <address> <CODE>` with the address shown next to '
        'the code, and allows it on the first device when both show the same check number.',
        '4. On the new computer, in Settings, Devices, Use this device as a computer: share a folder and switch on '
        'files, commands or apps. It then shows in the list action with a dev: id, while it is online.',
    ]
    lines += _address_lines()
    return '\n'.join(lines)


async def _group_lines(user_id: str) -> list[str]:
    """The person's device group (cognitrix/devices): their other Cognitrix installs, which sync everything
    with this one. Ones that lend themselves are listed above too, as computers with a dev: id."""
    try:
        from cognitrix.devices import service as service_module

        # The sync service the web process runs, never a new one: a task
        # worker has none, and making one there would hide the web's from it.
        svc = service_module._service  # noqa: SLF001
        if svc is None or svc.engine is None:
            return []
        status = await svc.status(user_id)
    except Exception:  # noqa: BLE001 - no group here
        return []
    if not status.get('grouped') or not status.get('mine'):
        return []
    others = [d for d in status.get('devices') or [] if not d.get('this') and not d.get('removed_at')]
    lines = [f"Your device group ({len(others)} other device(s); they sync everything with this one and are "
             'managed in Settings, Devices):']
    for d in others:
        state = 'online' if d.get('online') else 'offline'
        lines.append(f"- {d.get('name')} [device {d.get('id')}] ({d.get('platform') or 'unknown'}): {state}. "
                     'The person runs a chat there by picking it in the chat box computer chip (its tools then '
                     "work in that device's sandbox, or on the device itself with the Sandbox switch off); you can "
                     'with Run On Device. To work in its shared folders while the chat keeps running here, use it as '
                     'a computer (dev: id above) once the person lends it in Settings, Devices on that device.')
    return lines


async def _use(user_id: str, session_id: str, computer: str) -> dict[str, Any]:
    """Switch this chat's computer, like the person's computer chip (from the next turn)."""
    from cognitrix.sessions.base import Session

    def fail(code: str, text: str) -> dict[str, Any]:
        return {'ok': False, 'code': code, 'text': text}

    session = await Session.get(session_id) if session_id else None
    if session is None or str(getattr(session, 'user_id', '')) != str(user_id):
        return fail('no_chat', 'This only works inside a saved chat of the person.')
    if getattr(session, 'run_id', None) or getattr(session, 'task_id', None):
        return fail('task_run', "A task run's computer can't be changed. Start Chat with a computer instead.")
    if session.group_chat:
        # Each teammate uses a scratch session. The shared transcript owns the saved chat.
        return fail('team_chat', "A team chat's computer can't be changed. Use Start Chat with the chosen computer.")
    device = None
    if str(computer or '').strip().lower() not in SANDBOX:
        device, why = await pick_computer(user_id, computer)
        if device is None:
            return fail('not_found', why)
    new = str(device.id) if device is not None else None
    fields: dict[str, Any] = {'computer': new}
    if str(session.computer or '') != str(new or ''):
        # Sites allowed in a linked browser were for that browser: they don't follow the chat to another.
        from cognitrix.browser.act import without_sites
        fields['granted_access'] = without_sites(getattr(session, 'granted_access', None))
    # Only these fields, and on the running turn's own copy too: the turn saves that copy whole when it
    # ends, which would otherwise put the old computer back.
    await Session.update_one({'id': str(session.id)}, fields)
    _apply_to_live(str(session.id), fields)
    if device is None:
        return {'ok': True, 'code': '', 'fields': fields,
                'text': 'This chat works on its usual computer again from its next turn.'}
    return {'ok': True, 'code': '', 'fields': fields, 'text': (
        f'This chat works on {device.name} from its next turn (the chat box shows it). This turn stays where it '
        f"is. To work on {device.name} right now, use Start Chat with computer='{device.name}', or tell the "
        'person to send the next message.')}


async def serve(data: dict[str, Any]) -> dict[str, Any]:
    """The web process answering a task worker (the relay route checked the signature)."""
    return await perform(str(data.get('user_id') or ''), str(data.get('action') or ''),
                         str(data.get('computer') or ''), str(data.get('name') or ''),
                         str(data.get('session_id') or ''))


async def _without_web(user_id: str, action: str, computer: str, name: str) -> dict[str, Any]:
    """A worker that can't reach the web process: what the database alone can answer."""
    action = str(action or '').strip().lower()
    if action in ('list', 'rename', 'pair_steps'):
        out = await perform(user_id, action, computer, name, live=False)
        if action == 'list' and out.get('ok'):
            out['text'] += "\n(Couldn't reach the web app just now, so whether each computer is online isn't shown.)"
        return out
    return {'ok': False, 'code': 'no_web', 'text': "Couldn't reach the web app, where computers are connected. "
                                                   'Try again in a moment.'}


def _in_task_run() -> bool:
    """This call is part of a task run (its approvals carry no signed-in device)."""
    from cognitrix.tools.utils import current_execution_context

    return bool(getattr(current_execution_context(), 'task_id', None))


def risk_details(params: dict) -> str:
    """The approval card's text when a call asks."""
    action = str((params or {}).get('action') or '').strip().lower()
    computer = str((params or {}).get('computer') or '?')[:80]
    if action == 'use':
        return (f'Moves this chat onto your computer {computer}: from its next turn the agent works in the folders '
                'shared there')
    if action == 'unpair':
        return f'Unlinks your browser {computer}: agents can no longer use it'
    return f'Manage paired computers: {action or "?"}'


@tool(category=PAIRED_TOOL_CATEGORY)
async def manage_paired_computers(action: str, computer: str = '', name: str = '', *, parent: Any | None = None):
    """See and manage the computers the person's agents can work on: their own devices that lend themselves
    (their other Cognitrix installs, with a dev: id) and linked browsers (the same list as Settings, Computers).

    Actions:
    - list: every computer, online or offline, with its folders and what it allows; this server's addresses;
      and the person's device group (their other Cognitrix installs, which sync everything).
    - pair_steps: how the person adds a new computer: it joins their device group with `cognitrix pair` (they
      type the code; you never see it), then they lend it in Settings, Devices on that computer.
    - rename: give the linked browser `computer` the new `name`.
    - unpair: unlink the browser `computer`; agents lose it.
    - use: work on `computer` in this chat from your next turn, like the person's computer chip ('sandbox' goes
      back). The person approves moving the chat onto a computer. To do work on a computer right now, use Start
      Chat with its `computer` instead: that chat works there with the shell and file tools (the computer's own folder limits apply, commands ask the person) and reports
      back to you.

    Args:
        action (str): list, pair_steps, rename, unpair or use.
        computer (str, optional): The computer's name or id from list (rename, unpair, use).
        name (str, optional): The new name (rename).

    Returns:
        str: What was found or done.
    """
    from cognitrix.computer.paired import relay
    from cognitrix.computer.paired.hub import hub
    from cognitrix.tools.utils import current_execution_context

    refused = refusal(action)
    if refused is not None:
        return ToolOutcome.failure(refused['code'], refused['text'], denied=True)
    user_id = _person(parent) or ''
    ctx = current_execution_context()
    session_id = str(getattr(ctx, 'session_id', '') or '')
    if hub.serving:
        out = await perform(user_id, action, computer, name, session_id)
    else:
        out = await relay.send('paired_manage', {'user_id': user_id, 'action': action, 'computer': computer,
                                                 'name': name, 'session_id': session_id}, timeout=30)
        if not isinstance(out, dict) or 'ok' not in out:
            out = await _without_web(user_id, action, computer, name)
        elif out.get('ok') and isinstance(out.get('fields'), dict):
            # A terminal or editor turn runs in its own process and saves its own copy of the chat whole:
            # the web process changed the database, so change this copy too or its next save undoes it.
            _apply_to_live(session_id, out['fields'])
    if out.get('ok'):
        return ToolOutcome.success(str(out.get('text') or ''))
    return ToolOutcome.failure(str(out.get('code') or 'failed'), str(out.get('text') or ''),
                               denied=bool(out.get('denied')))
