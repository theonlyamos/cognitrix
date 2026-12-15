"""``cognitrix pair``: add this install to your device group from a terminal,
for machines without the desktop app (a VM set up with pip or uv, or the
engine download, where the command is ``cognitrix-engine pair``).

    cognitrix pair                         # show a code here; allow the device that uses it
    cognitrix pair 192.168.1.20:48215 K7QF-29XM
                                           # join the group of the device showing that code
    cognitrix pair ADDRESS CODE --fresh    # join, replacing what's here with the group's
    cognitrix pair --status                # this device and its group
    cognitrix pair --leave                 # take this device out of its group

When Cognitrix isn't running here, this command runs device sync itself while
it pairs. While it runs (a service on a server, or the app), the running app
holds a lock in the devices folder (identity.RunLock) and the command asks it
to pair instead, through a port on 127.0.0.1 and a token it wrote in the
devices folder (devices/control.py).

While it runs device sync itself, this command only pairs and syncs: it takes
no chat turns or computer work from the other devices (DeviceSync.pairing_only).
"""
from __future__ import annotations

import asyncio
import socket
import sys
import time
from typing import Any

FINAL = ('joined', 'denied', 'failed', 'canceled')
# After a yes: how long the new device may take to show up in the group.
ADMIT_WAIT_S = 90.0
# After joining: how long to let the first exchange run before this command ends.
FIRST_SYNC_S = 60.0
# Leaving with no app running here: how long to wait for the other devices to
# connect, so they hear of it now and needn't remove this device themselves.
LEAVE_CONNECT_S = 10.0

DESCRIPTION = '''Add this install to your device group, or take it out.

  %(prog)s                              show a code here; allow the device that uses it
  %(prog)s ADDRESS CODE                 join the group of the device showing that code
  %(prog)s ADDRESS CODE --fresh         join, replacing what's here with the group's
  %(prog)s --status                     this device and its group
  %(prog)s --leave                      take this device out of its group

Works whether or not Cognitrix is running here: a running Cognitrix (a service
on a server, or the app) does the pairing itself. Run it as the same account
that Cognitrix runs as.'''


def add_parser(subparsers) -> None:
    import argparse

    p = subparsers.add_parser('pair', help='Add this install to your device group (show a code, or join with one)',
                              description=DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('address', nargs='?', default='', help='The address the other device shows, like 192.168.1.20:48215')
    p.add_argument('code', nargs='?', default='', help='The code it shows, like K7QF-29XM')
    p.add_argument('--fresh', action='store_true',
                   help="Joining: replace this install's own agents, chats and the rest with the group's "
                        '(default: keep them and merge)')
    p.add_argument('--yes', '-y', action='store_true',
                   help="Showing a code: allow the device that uses it without asking. Leaving: don't ask first")
    p.add_argument('--status', action='store_true', help='Show this device and its group, and exit')
    p.add_argument('--leave', action='store_true',
                   help='Take this device out of its device group (what is here stays here)')
    p.add_argument('--user', default='', help="Email of the account whose group this is (default: this install's owner)")
    p.set_defaults(func=command)


def _port_busy(port: int, host: str = '0.0.0.0') -> bool:
    """Whether something already listens on the sync port here."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            # Windows: SO_REUSEADDR would let this bind on top of a listening
            # socket, and say the port is free while the app holds it.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host or '0.0.0.0', port))
        except OSError:
            return True
    return False


def _frozen() -> bool:
    return bool(getattr(sys, 'frozen', False))


def _pair_cmd() -> str:
    """This command as the person types it here: the engine download and the
    desktop app's engine have no ``cognitrix`` command, only ``cognitrix-engine``."""
    return 'cognitrix-engine pair' if _frozen() else 'cognitrix pair'


def _serve_cmd() -> str:
    """What keeps Cognitrix running on a server with this install."""
    return 'cognitrix-engine engine' if _frozen() else 'cognitrix --ui web'


def _running_here() -> str:
    """A Cognitrix runs here (it holds the lock) but doesn't answer this command."""
    return ("Cognitrix is running here, and it doesn't take pairing from a terminal (it is an older version, "
            'or runs as another account). Pair in its Settings › Devices, run this as the account Cognitrix '
            f'runs as, or update Cognitrix (or stop it) and run `{_pair_cmd()}` again.')


def _when(stamp: Any) -> str:
    try:
        return time.strftime('%Y-%m-%d %H:%M', time.localtime(int(stamp)))
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


def _print_status(status: dict[str, Any]) -> None:
    me = status.get('this') or {}
    print(f"This device: {me.get('name')} ({', '.join(me.get('addresses') or []) or 'no address yet'})")
    if not status.get('mine', True):
        print("This install's device group belongs to another account on it. Use --user with that account's email.")
        return
    if status.get('removed'):
        print(f'This device was removed from its device group. Run `{_pair_cmd()}` to join one again '
              f'(or `{_pair_cmd()} --leave` to forget the old group).')
        return
    if not status.get('grouped'):
        print(f'Not in a device group yet. Run `{_pair_cmd()}` here or on another device.')
        return
    devices = [d for d in status.get('devices') or [] if not d.get('this') and not d.get('removed_at')]
    if not devices:
        print('No other devices in the group yet.')
    for d in devices:
        if d.get('online') is None:
            # Read from the database: nothing here is connected to it right now.
            synced = _when(d.get('synced_at'))
            state = f'last synced {synced}' if synced else 'not synced yet'
        else:
            state = 'online' if d.get('online') else 'offline'
        print(f"- {d.get('name')} ({d.get('platform') or 'unknown'}): {state}")


async def _status(svc: Any, user_id: str) -> dict[str, Any]:
    """The service's status; when it isn't running here (this command only
    reads), the group's devices as the database lists them."""
    status = await svc.status(user_id)
    if svc.engine is not None or not status.get('grouped') or not status.get('mine'):
        return status
    from cognitrix.devices.engine import Engine

    me = svc.home.identity()
    engine = Engine(svc.db_path(), me.id, str(svc.home.group().get('owner') or ''), svc.keyring)
    peers = svc.home.settings().get('peers') or {}
    status['devices'] = [
        {'id': row['id'], 'name': row.get('name'), 'platform': row.get('platform'), 'removed_at': row.get('removed_at'),
         'this': row['id'] == me.id, 'online': None, 'synced_at': (peers.get(row['id']) or {}).get('synced_at')}
        for row in await asyncio.to_thread(engine.devices)]
    return status


class Local:
    """Device sync run by this command (Cognitrix isn't running here)."""

    remote = False

    def __init__(self, svc: Any, user: str):
        self.svc, self.user = svc, user

    async def status(self) -> dict[str, Any]:
        return await _status(self.svc, self.user)

    async def make_code(self) -> dict[str, Any]:
        return await self.svc.make_code(self.user)

    async def cancel_codes(self, invite: str) -> None:
        await self.svc.cancel_codes(invite)

    async def requests(self) -> list[dict[str, Any]]:
        return self.svc.pending_requests()

    async def decide(self, request_id: str, allow: bool, invite: str) -> None:
        self.svc.decide(request_id, allow, invite)

    async def start_join(self, address: str, code: str, fresh: bool) -> dict[str, Any]:
        return await self.svc.start_join(self.user, address, code, fresh=fresh)

    async def join_status(self) -> dict[str, Any]:
        state = self.svc.join_status(self.user)
        task = self.svc.join.get('task')
        if state and state.get('state') not in FINAL and task is not None and task.done():
            # The join ended without saying how (it never should): don't wait forever.
            state = {**state, 'state': 'stopped'}
        return state

    async def cancel_join(self, join: str | None) -> None:
        self.svc.cancel_join(self.user, join)

    async def leave(self, group: str | None) -> list[str]:
        return await self.svc.leave(self.user, group)

    async def sync_now(self) -> None:
        self.svc.sync_now()


class Remote:
    """The Cognitrix running here does the work (devices/control.py)."""

    remote = True

    def __init__(self, client: Any):
        self.client = client

    async def status(self) -> dict[str, Any]:
        return await self.client.call('status')

    async def make_code(self) -> dict[str, Any]:
        return await self.client.call('make_code')

    async def cancel_codes(self, invite: str) -> None:
        await self.client.call('cancel_codes', invite=invite)

    async def requests(self) -> list[dict[str, Any]]:
        return await self.client.call('requests') or []

    async def decide(self, request_id: str, allow: bool, invite: str) -> None:
        await self.client.call('decide', id=request_id, allow=allow, invite=invite)

    async def start_join(self, address: str, code: str, fresh: bool) -> dict[str, Any]:
        return await self.client.call('start_join', address=address, code=code, fresh=fresh)

    async def join_status(self) -> dict[str, Any]:
        return await self.client.call('join_status') or {}

    async def cancel_join(self, join: str | None) -> None:
        await self.client.call('cancel_join', join=join)

    async def leave(self, group: str | None) -> list[str]:
        return await self.client.call('leave', group=group) or []

    async def sync_now(self) -> None:
        await self.client.call('sync_now')


async def _ask(question: str) -> bool:
    try:
        answer = await asyncio.to_thread(input, question)
    except EOFError:
        # No keyboard (a script, a service): nobody checked the number.
        print('\nNo answer could be read here. Run it in a terminal, or with --yes to allow without asking.',
              file=sys.stderr)
        return False
    return answer.strip().lower() in ('y', 'yes')


def _members(status: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {d['id']: d for d in status.get('devices') or [] if not d.get('removed_at')}


def _others(status: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in _members(status).values() if not d.get('this')]


async def _show_code(api: Any, yes: bool) -> int:
    from cognitrix.devices.service import DeviceError

    try:
        made = await _make_code(api)
    except DeviceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # Until it is used up, the code is let go when this command ends however
    # it ends: a running app would otherwise keep showing it. Only this
    # code's requests are answered here: Settings or another terminal may
    # have made one of its own since.
    invite = str(made.get('invite') or '')
    open_code = True
    try:
        print(f"Code: {made['code']}  (for {made['expires_in'] // 60} minutes)")
        print('On your other device, pair with one of these addresses and the code:')
        for address in made.get('addresses') or []:
            print(f'  {address}')
        print(f"  e.g. {_pair_cmd()} {(made.get('addresses') or ['ADDRESS'])[0]} {made['code']}")
        print('  (or in the app there: Settings › Devices › Join a device)')
        deadline = time.monotonic() + made['expires_in']
        # A device that was removed and joins again is new too.
        known = set(_members(await api.status()))
        while time.monotonic() < deadline:
            requests = [r for r in await api.requests() if r.get('invite') == invite]
            if not requests:
                await asyncio.sleep(0.5)
                continue
            # One code, one request: whatever happens to it, this code is used up.
            request = requests[0]
            print(f"\n{request.get('name')} ({request.get('platform') or 'unknown'}) wants to join from "
                  f"{request.get('address') or 'somewhere'}. Check number: {request.get('check')}")
            print('Allow it only if the other device shows the same check number.')
            allow = yes or await _ask('Allow? [y/N] ')
            try:
                await api.decide(request['id'], allow, invite)
            except DeviceError:
                print(f'That request ran out before it was answered. Run `{_pair_cmd()}` again for a new code.',
                      file=sys.stderr)
                return 1
            open_code = False
            if not allow:
                print(f'Not allowed. Run `{_pair_cmd()}` again for a new code.')
                return 1
            return await _admitted(api, known, str(request.get('name') or 'The device'))
        print(f'The code expired. Run `{_pair_cmd()}` again for a new one.', file=sys.stderr)
        return 1
    finally:
        if open_code and api.remote:
            with _quietly():
                await api.cancel_codes(invite)


async def _make_code(api: Any) -> dict[str, Any]:
    """A code for ``_show_code``. Stopped while the running app is still
    answering, the code it made is let go all the same: the app has it
    before this command does, and would otherwise keep showing it."""
    making = asyncio.ensure_future(api.make_code())
    try:
        return await asyncio.shield(making)
    except asyncio.CancelledError:
        if not api.remote:
            making.cancel()
        else:
            with _quietly():
                made = await making
                await api.cancel_codes(str(made.get('invite') or ''))
        raise


class _quietly:
    """Cleaning up as the command ends: a failure there changes nothing."""

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        from cognitrix.devices.service import DeviceError

        return kind is not None and issubclass(kind, DeviceError)


async def _admitted(api: Any, known: set[str], name: str) -> int:
    """After a yes: wait for the device to be in the group, then let the
    first exchange with it run a while."""
    deadline = time.monotonic() + ADMIT_WAIT_S
    added = ''
    while time.monotonic() < deadline and not added:
        added = next((i for i in _members(await api.status()) if i not in known), '')
        if not added:
            await asyncio.sleep(0.5)
    if not added:
        print(f"{name} didn't finish joining. Run `{_pair_cmd()}` again for a new code.", file=sys.stderr)
        return 1
    print(f'{name} joined your device group. Sending it what is here...')
    await _first_sync(api, [added])
    _after_pairing(api)
    return 0


def _after_pairing(api: Any) -> None:
    if api.remote:
        print('The Cognitrix running here keeps syncing.')
    else:
        print(f'Start Cognitrix here as usual (on a server: `{_serve_cmd()}`) and it keeps syncing.')


async def _first_sync(api: Any, peers: list[str]) -> None:
    """Give the first exchange with ``peers`` up to a minute in all. Whatever
    is left goes when Cognitrix next runs here."""
    deadline = time.monotonic() + FIRST_SYNC_S
    await asyncio.sleep(1)
    while time.monotonic() < deadline:
        members = _members(await api.status())
        if all(d.get('online') and d.get('synced_at') and d.get('to_send') == 0
               for d in (members.get(peer) or {} for peer in peers)):
            return
        await asyncio.sleep(0.5)


async def _join(api: Any, address: str, code: str, fresh: bool) -> int:
    from cognitrix.devices.service import DeviceError

    try:
        # Kept from the start: stopped before the first look, it is still
        # this join (by its id) that gets canceled.
        state: dict[str, Any] = await api.start_join(address, code, fresh) or {}
    except DeviceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    join_id = state.get('id')
    told = waiting = False
    try:
        while True:
            state = await api.join_status()
            if state.get('id') not in (None, join_id):
                state = {'state': 'canceled', 'message': 'Another pairing started here in the meantime.'}
            if state.get('state') == 'waiting' and not told:
                told = True
                print(f"Asked {state.get('name') or address}. Check number: {state.get('check')}")
                print('Allow this device there if it shows the same check number.')
            if state.get('state') == 'finalizing' and state.get('waiting_for_runs') and not waiting:
                waiting = True
                print('Allowed. Waiting for task runs here to finish before replacing this install\'s data...')
            if not state or state.get('state') in (*FINAL, 'stopped'):
                break
            await asyncio.sleep(0.5)
    finally:
        if api.remote and state.get('state') in ('connecting', 'waiting'):
            # Stopped before an answer: the running app stops asking too.
            with _quietly():
                await api.cancel_join(join_id)
    if state.get('state') != 'joined':
        print(state.get('message') or f"Not joined: {state.get('state') or 'it stopped'}.", file=sys.stderr)
        return 1
    print('Joined your device group. Syncing...')
    deadline = time.monotonic() + FIRST_SYNC_S
    peers: list[str] = []
    while time.monotonic() < deadline and not peers:
        peers = [d['id'] for d in _others(await api.status()) if d.get('online')]
        if not peers:
            await asyncio.sleep(0.5)
    await api.sync_now()
    if peers:
        await _first_sync(api, peers)
    _after_pairing(api)
    return 0


async def _leave(api: Any, yes: bool) -> int:
    from cognitrix.devices.service import DeviceError

    status = await api.status()
    if not status.get('mine', True):
        print("This install's device group belongs to another account on it. Use --user with that account's email.",
              file=sys.stderr)
        return 1
    if not status.get('grouped') and not status.get('removed'):
        print('This device is not in a device group.')
        return 0
    if status.get('removed'):
        print('This device was removed from its device group.')
        if not yes and not await _ask("Forget that group here (its keys and the other devices' addresses)? "
                                      'What is here stays. [y/N] '):
            print('Kept as it is.')
            return 1
    else:
        if status.get('unavailable'):
            # Nothing could tell the other devices: keep the group until it can.
            print(f"{status['unavailable']} Leaving needs it, so this device stays in its group.", file=sys.stderr)
            return 1
        others = _others(status)
        names = ', '.join(str(d.get('name') or d['id']) for d in others) or 'no other devices'
        print(f'This device is in a device group with {names}.')
        if not yes and not await _ask('Leave it? Those devices stop syncing with this one; '
                                      'what is here stays here. [y/N] '):
            print('Still in the group.')
            return 1
        if not api.remote and others:
            # Freshly started here: give the others a moment to connect and
            # hear it, so they needn't remove this device themselves.
            deadline = time.monotonic() + LEAVE_CONNECT_S
            while time.monotonic() < deadline and not all(d.get('online') for d in _others(await api.status())):
                await asyncio.sleep(0.5)
    try:
        # The group shown above, and no other: one joined since is asked about again.
        untold = await api.leave(status.get('group_id') or None)
    except DeviceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if status.get('removed'):
        print('Forgot the device group this device was removed from. It can join another one now.')
        return 0
    print('Left the device group. What is here stays on this device.')
    if untold:
        print(f"These devices didn't confirm they heard it: {', '.join(untold)}. If this device still shows in "
              'their Settings › Devices, remove it there.')
    return 0


async def _act(api: Any, args: Any) -> int:
    if args.leave:
        return await _leave(api, args.yes)
    if args.address:
        return await _join(api, args.address, args.code, args.fresh)
    return await _show_code(api, args.yes)


async def _running(svc: Any, email: str) -> Remote | None:
    """The Cognitrix running here, when it takes pairing from a terminal and
    answers. A file left by one that stopped without cleaning up answers nothing."""
    from cognitrix.devices import control
    from cognitrix.devices.service import DeviceError

    info = control.read(svc.home.folder())
    if not info:
        return None
    remote = Remote(control.ControlClient(info, email))
    try:
        await remote.client.call('ping')
    except DeviceError as exc:
        if exc.status in (503, 502):
            return None  # nothing listening there
        raise
    return remote


async def run(args: Any) -> int:
    from cognitrix.devices.service import DeviceError, service

    if bool(args.address) != bool(args.code):
        print('Give both the address and the code the other device shows, or neither to show a code here.',
              file=sys.stderr)
        return 2
    if args.fresh and not args.address:
        print('--fresh is for joining: give the address and the code the other device shows.', file=sys.stderr)
        return 2
    leave = getattr(args, 'leave', False)
    args.leave = leave
    if leave and (args.address or args.status):
        print('--leave goes alone: no address, code or --status with it.', file=sys.stderr)
        return 2
    email = getattr(args, 'user', '') or ''
    svc = service()
    # A running Cognitrix first, before opening any database here: it finds
    # the account in its own (a relative database path would point elsewhere
    # from another folder), and status needs no lock taken from it.
    try:
        remote = await _running(svc, email)
        if remote is not None:
            if args.status:
                _print_status(await remote.status())
                return 0
            return await _act(remote, args)
    except DeviceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    from cognitrix.cli import main_assistant as cli_agent
    from cognitrix.cli.core import run_configuration

    await run_configuration()
    try:
        user = await cli_agent.cli_owner(email)
    except cli_agent.NoSuchUser:
        print(f'No account with the email {email}', file=sys.stderr)
        return 1
    user_id = cli_agent._key(user)  # noqa: SLF001
    if not user_id:
        print(f'This install has no account yet. Start Cognitrix once (`{_serve_cmd()}`) and sign up first. '
              'If it is running, run this from the folder it runs in, as the same account.',
              file=sys.stderr)
        return 1
    if args.status:
        try:
            svc.db_path()
        except DeviceError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        # Only reads: no lock taken, so a Cognitrix starting meanwhile gets it.
        _print_status(await _status(svc, user_id))
        return 0
    # The running app holds the lock whether or not it is in a group.
    if not svc.claim():
        print(_running_here(), file=sys.stderr)
        return 1
    try:
        # The port also catches a version of the app from before the lock, or
        # one running as another account (its own devices folder).
        port = svc._port()  # noqa: SLF001
        if _port_busy(port, svc.host):
            print(f'Port {port} is in use: Cognitrix is probably running here. If it runs as another account '
                  f'(a service), run `{_pair_cmd()}` as that account; or pair in its Settings › Devices, '
                  'or stop it and run this again.', file=sys.stderr)
            return 1
        svc.pairing_only = True
        await svc.start()
        return await _act(Local(svc, user_id), args)
    finally:
        await svc.stop()


async def command(args: Any) -> None:
    code = await run(args)
    if code:
        sys.exit(code)
