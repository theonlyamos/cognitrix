"""``cognitrix pair``: add this install to your device group from a terminal,
for machines without the desktop app (a VM set up with pip or uv).

    cognitrix pair                         # show a code here; allow the device that uses it
    cognitrix pair 192.168.1.20:48215 K7QF-29XM
                                           # join the group of the device showing that code
    cognitrix pair ADDRESS CODE --fresh    # join, replacing what's here with the group's
    cognitrix pair --status                # this device and its group

Pairing needs this install's device sync to itself: while Cognitrix runs here,
pair in its Settings › Devices instead (the running app holds a lock in the
devices folder, see identity.RunLock). Once paired, start Cognitrix as usual
(``cognitrix --ui web`` on a server) and it keeps syncing.

While it runs, this command only pairs and syncs: it takes no chat turns or
computer work from the other devices (DeviceSync.pairing_only).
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
RUNNING_HERE = ('Cognitrix is running here. Pair in its Settings › Devices, or stop it and run this again.')


def add_parser(subparsers) -> None:
    p = subparsers.add_parser('pair', help='Add this install to your device group (show a code, or join with one)')
    p.add_argument('address', nargs='?', default='', help='The address the other device shows, like 192.168.1.20:48215')
    p.add_argument('code', nargs='?', default='', help='The code it shows, like K7QF-29XM')
    p.add_argument('--fresh', action='store_true',
                   help="Joining: replace this install's own agents, chats and the rest with the group's "
                        '(default: keep them and merge)')
    p.add_argument('--yes', '-y', action='store_true', help="Showing a code: allow the device that uses it without asking")
    p.add_argument('--status', action='store_true', help='Show this device and its group, and exit')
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
        print(f'This device was removed from its device group. Run `{_pair_cmd()}` to join one again.')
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


async def _show_code(svc: Any, user_id: str, yes: bool) -> int:
    from cognitrix.devices.service import DeviceError

    try:
        made = await svc.make_code(user_id)
    except DeviceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Code: {made['code']}  (for {made['expires_in'] // 60} minutes)")
    print('On your other device, pair with one of these addresses and the code:')
    for address in made.get('addresses') or []:
        print(f'  {address}')
    print(f"  e.g. cognitrix pair {(made.get('addresses') or ['ADDRESS'])[0]} {made['code']}")
    deadline = time.monotonic() + made['expires_in']
    # A device that was removed and joins again is new too.
    known = set(_members(await svc.status(user_id)))
    while time.monotonic() < deadline:
        requests = svc.pending_requests()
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
            svc.decide(request['id'], allow)
        except DeviceError:
            print(f'That request ran out before it was answered. Run `{_pair_cmd()}` again for a new code.',
                  file=sys.stderr)
            return 1
        if not allow:
            print(f'Not allowed. Run `{_pair_cmd()}` again for a new code.')
            return 1
        return await _admitted(svc, user_id, known, str(request.get('name') or 'The device'))
    print(f'The code expired. Run `{_pair_cmd()}` again for a new one.', file=sys.stderr)
    return 1


async def _admitted(svc: Any, user_id: str, known: set[str], name: str) -> int:
    """After a yes: wait for the device to be in the group, then let the
    first exchange with it run a while."""
    deadline = time.monotonic() + ADMIT_WAIT_S
    added = ''
    while time.monotonic() < deadline and not added:
        added = next((i for i in _members(await svc.status(user_id)) if i not in known), '')
        if not added:
            await asyncio.sleep(0.5)
    if not added:
        print(f"{name} didn't finish joining. Run `{_pair_cmd()}` again for a new code.", file=sys.stderr)
        return 1
    print(f'{name} joined your device group. Sending it what is here...')
    await _first_sync(svc, user_id, [added])
    print(f'Start Cognitrix here as usual (on a server: `{_serve_cmd()}`) and it keeps syncing.')
    return 0


async def _first_sync(svc: Any, user_id: str, peers: list[str]) -> None:
    """Give the first exchange with ``peers`` up to a minute in all. Whatever
    is left goes when Cognitrix next runs here."""
    deadline = time.monotonic() + FIRST_SYNC_S
    await asyncio.sleep(1)
    while time.monotonic() < deadline:
        members = _members(await svc.status(user_id))
        if all(d.get('online') and d.get('synced_at') and d.get('to_send') == 0
               for d in (members.get(peer) or {} for peer in peers)):
            return
        await asyncio.sleep(0.5)


async def _join(svc: Any, user_id: str, address: str, code: str, fresh: bool) -> int:
    from cognitrix.devices.service import DeviceError

    try:
        await svc.start_join(user_id, address, code, fresh=fresh)
    except DeviceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    told = waiting = False
    while True:
        state = svc.join_status(user_id)
        if state.get('state') == 'waiting' and not told:
            told = True
            print(f"Asked {state.get('name') or address}. Check number: {state.get('check')}")
            print('Allow this device there if it shows the same check number.')
        if state.get('state') == 'finalizing' and state.get('waiting_for_runs') and not waiting:
            waiting = True
            print('Allowed. Waiting for task runs here to finish before replacing this install\'s data...')
        if state.get('state') in FINAL:
            break
        task = svc.join.get('task')
        if not state or (task is not None and task.done()):
            # The join ended without saying how (it never should): don't wait forever.
            state = svc.join_status(user_id)
            break
        await asyncio.sleep(0.5)
    if state.get('state') != 'joined':
        print(state.get('message') or f"Not joined: {state.get('state') or 'it stopped'}.", file=sys.stderr)
        return 1
    print('Joined your device group. Syncing...')
    deadline = time.monotonic() + FIRST_SYNC_S
    while time.monotonic() < deadline and not svc.channels:
        await asyncio.sleep(0.5)
    svc.sync_now()
    if svc.channels:
        await _first_sync(svc, user_id, list(svc.channels))
    print(f'Start Cognitrix here as usual (on a server: `{_serve_cmd()}`) and it keeps syncing.')
    return 0


async def run(args: Any) -> int:
    from cognitrix.cli import main_assistant as cli_agent
    from cognitrix.cli.core import run_configuration
    from cognitrix.devices.service import DeviceError, service

    if bool(args.address) != bool(args.code):
        print('Give both the address and the code the other device shows, or neither to show a code here.',
              file=sys.stderr)
        return 2
    if args.fresh and not args.address:
        print('--fresh is for joining: give the address and the code the other device shows.', file=sys.stderr)
        return 2
    await run_configuration()
    try:
        user = await cli_agent.cli_owner(getattr(args, 'user', '') or '')
    except cli_agent.NoSuchUser:
        print(f'No account with the email {args.user}', file=sys.stderr)
        return 1
    user_id = cli_agent._key(user)  # noqa: SLF001
    if not user_id:
        print(f'This install has no account yet. Start Cognitrix once (`{_serve_cmd()}`) and sign up first.',
              file=sys.stderr)
        return 1
    svc = service()
    if args.status:
        try:
            svc.db_path()
        except DeviceError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        _print_status(await _status(svc, user_id))
        return 0
    # The running app holds the lock whether or not it is in a group; the
    # port also catches a version of it from before the lock.
    if not svc.claim():
        print(RUNNING_HERE, file=sys.stderr)
        return 1
    try:
        port = svc._port()  # noqa: SLF001
        if _port_busy(port, svc.host):
            print(f'Port {port} is in use: Cognitrix is probably running here. Pair in its Settings › Devices, '
                  'or stop it and run this again.', file=sys.stderr)
            return 1
        svc.pairing_only = True
        await svc.start()
        if args.address:
            return await _join(svc, user_id, args.address, args.code, args.fresh)
        return await _show_code(svc, user_id, args.yes)
    finally:
        await svc.stop()


async def command(args: Any) -> None:
    code = await run(args)
    if code:
        sys.exit(code)
