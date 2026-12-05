"""Manage Paired Computers: the person's own computers their agents can work on
(cognitrix/computer/paired), the same list as Settings > Computers.

One tool, one ``action``:

- ``list``: each paired computer (online or not, folders, what it allows),
  pairing requests from the tailnet waiting for the person, and this server's
  addresses (its Tailscale private address first), so an agent setting up a
  new computer knows what to tell ``cognitrix connect``.
- ``pair_code``: a one-time pairing code (10 minutes, used once) and the
  ready ``cognitrix connect`` command for it. What a new computer shares is
  still chosen on that computer, all off until its owner turns it on.
- ``rename``: a new name for one computer.
- ``unpair``: forget a computer; it is told and forgets its token. The
  approval policy asks first (``destructive_ops``).
- ``deny_request``: turn down a computer asking to pair over the tailnet.
- ``approve_request``: let one in. The person approves this exact call on its
  card every time (no remembered answer, reviewer or auto-approve stands in,
  ``permissions.needs_person``), and only a card answered in the app or website
  counts: the yes is tied to that signed-in device like the button in Settings >
  Computers (``store.decide_request``), so a device that came in by a code less
  than a day ago can't give it, and the yes stops counting if that device signs
  out before the computer finishes pairing. A notification, chat app or email
  answer carries no device, so the call is refused.

The pairing codes, requests and live connections live in the web process. A
task worker sends the call there over the signed relay (``serve``).
"""
from __future__ import annotations

import time
from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome

PAIRED_TOOL_CATEGORY = 'computers'
TOOL_NAME = 'manage_paired_computers'
ACTIONS = ('list', 'pair_code', 'rename', 'unpair', 'deny_request', 'approve_request')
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


def _describe(device: dict[str, Any]) -> str:
    kind = 'browser' if device.get('client') == 'browser' else (device.get('platform') or 'computer')
    state = 'online' if device.get('online') else f"offline (last seen {_when(device.get('last_seen_at'))})"
    if device.get('online') and device.get('paused'):
        state = 'online, agents paused there'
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
    return None, f'No paired computer called {which}. The list action shows them.'


async def _account(user_id: str) -> str:
    try:
        from cognitrix.models import User

        user = await User.find_one({'id': str(user_id)})
    except Exception:
        user = None
    name = str(getattr(user, 'name', '') or '').strip()
    email = str(getattr(user, 'email', '') or '').strip()
    return ' · '.join(p for p in (name, email) if p)[:160] or 'your account'


async def perform(user_id: str, action: str, computer: str = '', name: str = '',
                  request_id: str = '', approved: bool = False, approval_sid: str = '') -> dict[str, Any]:
    """Do it in this (web) process: {ok, code, text}."""
    from cognitrix.computer.paired import store

    def fail(code: str, text: str) -> dict[str, Any]:
        return {'ok': False, 'code': code, 'text': text}

    if not user_id:
        return fail('no_person', "There's no person in this chat whose computers these would be.")
    action = str(action or '').strip().lower()

    if action == 'list':
        devices = [store.view(d) for d in await store.devices_of(user_id)]
        lines = [f'{len(devices)} paired computer(s):' if devices else 'No paired computers yet.']
        lines += [_describe(d) for d in devices]
        waiting = store.requests_of(user_id)
        if waiting:
            lines.append('Asking to pair over the tailnet (the person approves or declines in Settings, Computers):')
            lines += [f"- {r.get('name')} [request {r.get('id')}] from tailnet machine {r.get('node')}, "
                      f"Tailscale login {r.get('login')}" for r in waiting]
        lines += _address_lines()
        return {'ok': True, 'code': '', 'text': '\n'.join(lines)}

    if action == 'pair_code':
        item = store.make_code(user_id, await _account(user_id))
        minutes = max(1, round((item.expires - time.time()) / 60))
        found = server_addresses()
        url = found[0][1] if found else '<your Cognitrix address>'
        lines = [f'Pairing code: {item.code} (works once, for {minutes} minutes).',
                 'On the new computer, as the user agents should work as, run:',
                 f'  cognitrix connect {url} --code {item.code} --folder <folder to share>',
                 'Add --folder for each folder; --read-only, --no-commands, --apps and --terminal choose what '
                 'agents may do there (all off unless given). The computer asks "Allow?" before anything is shared.']
        lines += _address_lines()
        return {'ok': True, 'code': '', 'text': '\n'.join(lines)}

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
        await store.unpair_device(user_id, device.id, actor='agent')
        return {'ok': True, 'code': '', 'text': f'Unpaired {device.name}. It was told and forgot its token; '
                                                 'pairing it again needs a new code.'}

    if action == 'deny_request':
        try:
            item = await store.decide_request(user_id, str(request_id or '').strip(), False)
        except store.PairingError as exc:
            return fail(exc.code, exc.message)
        return {'ok': True, 'code': '', 'text': f"Declined {item.get('name')} asking to pair."}

    if action == 'approve_request':
        if not approved:
            return {**fail('approval_required', 'Letting a computer pair only happens after the person approves this '
                                                 "exact call on its card (remembered and automatic approvals don't "
                                                 'count). Ask them.'), 'denied': True}
        if not approval_sid:
            return {**fail('approve_on_device', 'That yes came from somewhere that is not signed in to Cognitrix (a '
                                                 'notification, chat app or email). Ask the person to approve it on '
                                                 'the card in the Cognitrix app or website, or in Settings, '
                                                 'Computers.'), 'denied': True}
        try:
            item = await store.decide_request(user_id, str(request_id or '').strip(), True, approval_sid)
        except store.PairingError as exc:
            return fail(exc.code, exc.message)
        return {'ok': True, 'code': '', 'text': f"Approved {item.get('name')} (Tailscale login {item.get('login')}). "
                                                 'It now picks its folders and finishes pairing by itself.'}

    return fail('bad_action', f"Unknown action {action!r}. Use one of: {', '.join(ACTIONS)}.")


async def serve(data: dict[str, Any]) -> dict[str, Any]:
    """The web process answering a task worker (the relay route checked the signature)."""
    return await perform(str(data.get('user_id') or ''), str(data.get('action') or ''),
                         str(data.get('computer') or ''), str(data.get('name') or ''),
                         str(data.get('request_id') or ''), bool(data.get('approved')),
                         str(data.get('approval_sid') or ''))


def risk_details(params: dict) -> str:
    """The approval card's text when a call asks."""
    action = str((params or {}).get('action') or '').strip().lower()
    computer = str((params or {}).get('computer') or '?')[:80]
    if action == 'approve_request':
        return (f"Lets the computer asking to pair (request {str((params or {}).get('request_id') or '?')[:40]}) into "
                'your account. Approve only if you started this from that computer yourself')
    if action == 'unpair':
        return (f'Unpairs your computer {computer}: agents can no longer use it, and it has to pair again with a '
                'new code')
    return f'Manage paired computers: {action or "?"}'


@tool(category=PAIRED_TOOL_CATEGORY)
async def manage_paired_computers(action: str, computer: str = '', name: str = '', request_id: str = '', *,
                                  approved: bool = False, approval_sid: str = '', parent: Any | None = None):
    """See and manage the person's paired computers: their own PCs, VMs and linked browsers that agents can work
    on (the same list as Settings, Computers).

    Actions:
    - list: every paired computer, online or offline, with its folders and what it allows; computers asking to
      pair over the tailnet; and this server's addresses (its Tailscale private address first). Use the address
      for `cognitrix connect` when helping set up a new computer.
    - pair_code: a one-time pairing code (10 minutes, used once) plus the exact `cognitrix connect` command to run
      on the new computer. Give the code to the person; what the computer shares is chosen on that computer.
    - rename: give `computer` the new `name`.
    - unpair: forget `computer`; agents lose it and it must pair again with a new code.
    - deny_request: decline a computer asking to pair over the tailnet (`request_id` from list).
    - approve_request: let that computer pair (`request_id` from list). The person approves this on a card every
      time, in the Cognitrix app or website; only ask when they say they started it from that computer.

    Args:
        action (str): list, pair_code, rename, unpair, deny_request or approve_request.
        computer (str, optional): The computer's name or id from list (rename, unpair).
        name (str, optional): The new name (rename).
        request_id (str, optional): The pairing request's id from list (deny_request, approve_request).

    Returns:
        str: What was found or done.
    """
    from cognitrix.computer.paired import relay
    from cognitrix.computer.paired.hub import hub

    user_id = _person(parent) or ''
    if hub.serving:
        out = await perform(user_id, action, computer, name, request_id, approved, approval_sid)
    else:
        out = await relay.send('paired_manage', {'user_id': user_id, 'action': action, 'computer': computer,
                                                 'name': name, 'request_id': request_id, 'approved': approved,
                                                 'approval_sid': approval_sid}, timeout=30)
        if not isinstance(out, dict) or 'ok' not in out:
            out = {'ok': False, 'code': 'no_web', 'text': "Couldn't reach the web app, where paired computers are "
                                                          'kept. Try again in a moment.'}
    if out.get('ok'):
        return ToolOutcome.success(str(out.get('text') or ''))
    return ToolOutcome.failure(str(out.get('code') or 'failed'), str(out.get('text') or ''),
                               denied=bool(out.get('denied')))
