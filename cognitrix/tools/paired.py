"""Manage Paired Computers: the person's own computers their agents can work on
(cognitrix/computer/paired), the same list as Settings > Computers.

One tool, one ``action``:

- ``list``: each paired computer (online or not, folders, what it allows),
  pairing requests from the tailnet waiting for the person, and this server's
  addresses (its Tailscale private address first), so an agent setting up a
  new computer knows what to tell ``cognitrix connect``.
- ``pair_steps``: how to pair a new computer: the person makes the code in
  Settings > Computers > Pair a computer (the agent never sees it), and the
  ``cognitrix connect`` command to type it into, with this server's address.
- ``rename``: a new name for one computer.
- ``unpair``: forget a computer; it is told and forgets its token. The
  approval policy asks first (``destructive_ops``).
- ``use``: work on a computer in this chat from its next turn, like the
  computer chip in the chat box (``computer='sandbox'`` goes back). To work on a
  computer straight away, Start Chat takes a ``computer`` too: that chat works
  there with the usual shell and file tools, and reports back.
- ``deny_request``: turn down a computer asking to pair over the tailnet.
- ``approve_request``: let one in. The person approves this exact call on its
  card every time (no remembered answer, reviewer or auto-approve stands in,
  ``permissions.needs_person``), and only a card answered in the app or website
  counts: the yes is tied to that signed-in device like the button in Settings >
  Computers (``store.decide_request``), so a device that came in by a code less
  than a day ago can't give it, and the yes stops counting if that device signs
  out before the computer finishes pairing. A notification, chat app or email
  answer carries no device, so the call is refused.

Who may: the person themselves, in their own chats. A call made with an API
key (which can be limited to less than the whole account), or from a chat
app, email, a shared chat or a public link, or in a chat one of those started
(``safety/caller_limits.py``), is refused before anything runs (``refusal``). Task runs, the terminal and editors can't approve a request,
and task runs can't move a chat (``use``).

The pairing codes, requests and live connections live in the web process. A
task worker sends the call there over the signed relay (``serve``).
"""
from __future__ import annotations

from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome

PAIRED_TOOL_CATEGORY = 'computers'
TOOL_NAME = 'manage_paired_computers'
ACTIONS = ('list', 'pair_steps', 'rename', 'unpair', 'use', 'deny_request', 'approve_request')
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
    return None, f'No paired computer called {which}. The list action shows them.'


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
    try:
        from cognitrix.safety.approval_gate import web_turn_ctx
        origin = str((web_turn_ctx.get(None) or {}).get('origin') or '')
    except Exception:
        origin = ''
    if action == 'approve_request' and (origin in ('editor', 'terminal') or _in_task_run()):
        return no('approve_in_settings', "A computer asking to pair can't be let in from here: the yes has to come "
                                         'from the person on a signed-in device. Ask them to approve it in Settings, '
                                         f'Computers ({SETTINGS_LINK}).')
    if action == 'use' and _in_task_run():
        return no('task_run', "A task run's computer can't be changed. Start Chat with a computer instead.")
    return None


async def perform(user_id: str, action: str, computer: str = '', name: str = '',
                  request_id: str = '', approved: bool = False, approval_sid: str = '',
                  session_id: str = '', in_task_run: bool = False, live: bool = True) -> dict[str, Any]:
    """Do it in this (web) process: {ok, code, text}. ``live`` False: a worker reading only the database."""
    from cognitrix.computer.paired import store

    def fail(code: str, text: str) -> dict[str, Any]:
        return {'ok': False, 'code': code, 'text': text}

    if not user_id:
        return fail('no_person', "There's no person in this chat whose computers these would be.")
    action = str(action or '').strip().lower()

    if action == 'list':
        devices = [store.view(d) for d in await store.devices_of(user_id)]
        lines = [f'{len(devices)} paired computer(s):' if devices else 'No paired computers yet.']
        lines += [_describe(d, live) for d in devices]
        waiting = store.requests_of(user_id)
        if waiting:
            lines.append('Asking to pair over the tailnet (the person approves or declines in Settings, Computers):')
            lines += [f"- {r.get('name')} [request {r.get('id')}] from tailnet machine {r.get('node')}, "
                      f"Tailscale login {r.get('login')}" for r in waiting]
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
        return {'ok': True, 'code': '', 'text': f'Unpaired {device.name}. It was told and forgot its token; '
                                                 'pairing it again needs a new code.'}

    if action == 'use':
        return await _use(user_id, session_id, computer)

    if action == 'deny_request':
        try:
            item = await store.decide_request(user_id, str(request_id or '').strip(), False)
        except store.PairingError as exc:
            return fail(exc.code, exc.message)
        return {'ok': True, 'code': '', 'text': f"Declined {item.get('name')} asking to pair."}

    if action == 'approve_request':
        if in_task_run:
            return {**fail('approve_in_settings', "A task run can't approve a computer asking to pair: its approvals "
                                                  "don't say which signed-in device gave them. Ask the person to "
                                                  f'approve it in Settings, Computers ({SETTINGS_LINK}).'),
                    'denied': True}
        if not approved:
            return {**fail('approval_required', 'Letting a computer pair only happens after the person approves this '
                                                 "exact call on its card (remembered and automatic approvals don't "
                                                 'count). Ask them.'), 'denied': True}
        if not approval_sid:
            return {**fail('approve_on_device', "That yes didn't say which signed-in device gave it, so it can't let "
                                                 'a computer in. That happens when it was answered outside a chat '
                                                 'card on the Cognitrix app or website (a notification, chat app, '
                                                 'email, the terminal or an editor), or on a sign-in from before '
                                                 'this check existed. Ask the person to approve it in Settings, '
                                                 f'Computers ({SETTINGS_LINK}), or to sign in again and approve '
                                                 'the card.'),
                    'denied': True}
        try:
            item = await store.decide_request(user_id, str(request_id or '').strip(), True, approval_sid)
        except store.PairingError as exc:
            return fail(exc.code, exc.message)
        return {'ok': True, 'code': '', 'text': f"Approved {item.get('name')} (Tailscale login {item.get('login')}). "
                                                 'It now picks its folders and finishes pairing by itself.'}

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


def pair_steps() -> str:
    """How the person pairs a new computer. The code itself stays with them: it lets a
    computer into their account, so it never passes through a chat."""
    found = server_addresses()
    url = found[0][1] if found else '<your Cognitrix address>'
    lines = [
        f'1. The person opens Settings, Computers ({SETTINGS_LINK}) and presses Pair a computer. It shows a one-time '
        'code (10 minutes, used once). They keep it to themselves: you never need it.',
        '2. On the new computer, as the user agents should work as, make the folder to share if it is new '
        '(mkdir -p ~/work), then the person runs, typing in their code:',
        f'   cognitrix connect {url} --code <CODE> --folder ~/work',
        '   It asks "Allow?" in the terminal before anything is shared, so the person runs it there themselves.',
        '   `cognitrix` is the Python package (uv tool install cognitrix). A Linux machine without Python, such '
        'as a cloud VM with no screen, can use the engine download from the release instead '
        '(cognitrix-engine-<version>-linux-<x86_64|aarch64>.tar.gz) or the desktop app\'s .deb/.rpm: the same command '
        'is then cognitrix-engine connect (in the package, /usr/lib/Cognitrix/engine/cognitrix-engine), with the same '
        'flags.',
        '3. What agents may do there: with only --folder, files can be read and changed and commands run (each '
        'command asks the person first, unless they saved an Always allow for it). Add --read-only to only let them look, --no-commands to stop commands, '
        'and --apps or --terminal for those. For a look-only computer: --folder ~/work --read-only --no-commands.',
        '4. After it pairs, plain `cognitrix connect` reconnects. To run it as a system service (systemd), pair '
        'with COGNITRIX_PAIRED_KEYCHAIN=0 in front of the command and set the same in the service, so the token '
        "goes in a file the service can read rather than a desktop keychain it can't; the cloud-computer-tailscale "
        'skill has the whole service setup. The list action then shows the computer.',
    ]
    lines += _address_lines()
    lines += [
        'Another Cognitrix install of the person (a laptop, or a VM set up with pip or uv) can instead join their '
        'device group, which syncs everything and can lend itself as a computer: the person shows a code in '
        'Settings, Devices (or runs `cognitrix pair` there), then on the new install runs '
        '`cognitrix pair <address> <CODE>` and checks the check number matches on both.',
    ]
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
                     'Run a chat there with Runs on or Run On Device; work in its folders by using it as a '
                     'computer (dev: id above) once the person lends it in Settings, Devices on that device.')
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
                         str(data.get('request_id') or ''), bool(data.get('approved')),
                         str(data.get('approval_sid') or ''), str(data.get('session_id') or ''),
                         bool(data.get('in_task_run')))


async def _without_web(user_id: str, action: str, computer: str, name: str) -> dict[str, Any]:
    """A worker that can't reach the web process: what the database alone can answer."""
    action = str(action or '').strip().lower()
    if action in ('list', 'rename', 'pair_steps'):
        out = await perform(user_id, action, computer, name, live=False)
        if action == 'list' and out.get('ok'):
            out['text'] += ("\n(Couldn't reach the web app just now, so whether each computer is online, and "
                            'computers asking to pair, are not shown.)')
        return out
    return {'ok': False, 'code': 'no_web', 'text': "Couldn't reach the web app, where paired computers are connected. "
                                                   'Try again in a moment.'}


def _in_task_run() -> bool:
    """This call is part of a task run (its approvals carry no signed-in device)."""
    from cognitrix.tools.utils import current_execution_context

    return bool(getattr(current_execution_context(), 'task_id', None))


def _caller() -> str:
    """The person whose turn this is, for showing only their own things on a card."""
    from cognitrix.tools.utils import current_execution_context

    try:
        from cognitrix.safety.approval_gate import web_turn_ctx
        key = str((web_turn_ctx.get(None) or {}).get('user_key') or '')
    except Exception:
        key = ''
    return key or str(getattr(current_execution_context(), 'user_id', '') or '')


def _request_identity(request_id: str) -> str:
    """The computer asking to pair, as the person can check it: its name, tailnet machine and login.
    Only one of the caller's own requests, still waiting, is described."""
    request_id = str(request_id or '').strip()
    caller = _caller()
    item = None
    if caller and request_id:
        try:
            from cognitrix.computer.paired import store
            item = next((r for r in store.requests_of(caller) if str(r.get('id')) == request_id), None)
        except Exception:
            item = None
    if item is None:
        return f'request {request_id[:40] or "?"}'
    parts = [f'"{str(item.get("name") or "?")[:80]}"']
    if item.get('node'):
        parts.append(f'tailnet machine {str(item["node"])[:120]}')
    if item.get('login'):
        parts.append(f'Tailscale login {str(item["login"])[:120]}')
    return ', '.join(parts)


def risk_details(params: dict) -> str:
    """The approval card's text when a call asks."""
    action = str((params or {}).get('action') or '').strip().lower()
    computer = str((params or {}).get('computer') or '?')[:80]
    if action == 'use':
        return (f'Moves this chat onto your computer {computer}: from its next turn the agent works in the folders '
                'shared there')
    if action == 'approve_request':
        return (f"Lets the computer asking to pair ({_request_identity((params or {}).get('request_id'))}) into "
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
    - list: every paired computer, online or offline, with its folders and what it allows (including the
      person's own devices that lend themselves, with a dev: id); computers asking to pair over the tailnet;
      this server's addresses (its Tailscale private address first), for `cognitrix connect` when helping set
      up a new computer; and the person's device group (their other Cognitrix installs, which sync everything).
    - pair_steps: how the person pairs a new computer: they make the one-time code in Settings, Computers (you
      never see it) and type it into the `cognitrix connect` command given here with this server's address.
    - rename: give `computer` the new `name`.
    - unpair: forget `computer`; agents lose it and it must pair again with a new code.
    - use: work on `computer` in this chat from your next turn, like the person's computer chip ('sandbox' goes
      back). The person approves moving the chat onto a computer. To do work on a computer right now, use Start
      Chat with its `computer` instead: that chat works there with the shell and file tools (the computer's own folder limits apply, commands ask the person) and reports
      back to you.
    - deny_request: decline a computer asking to pair over the tailnet (`request_id` from list).
    - approve_request: let that computer pair (`request_id` from list). The person approves this on a card every
      time, in the Cognitrix app or website; only ask when they say they started it from that computer.

    Args:
        action (str): list, pair_steps, rename, unpair, use, deny_request or approve_request.
        computer (str, optional): The computer's name or id from list (rename, unpair, use).
        name (str, optional): The new name (rename).
        request_id (str, optional): The pairing request's id from list (deny_request, approve_request).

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
    in_task_run = _in_task_run()
    if hub.serving:
        out = await perform(user_id, action, computer, name, request_id, approved, approval_sid, session_id,
                            in_task_run)
    else:
        out = await relay.send('paired_manage', {'user_id': user_id, 'action': action, 'computer': computer,
                                                 'name': name, 'request_id': request_id, 'approved': approved,
                                                 'approval_sid': approval_sid, 'session_id': session_id,
                                                 'in_task_run': in_task_run}, timeout=30)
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
