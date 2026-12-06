"""``cognitrix pair``: add this install to your device group from a terminal,
for machines without the desktop app (a VM set up with pip or uv).

    cognitrix pair                         # show a code here; allow the device that uses it
    cognitrix pair 192.168.1.20:48215 K7QF-29XM
                                           # join the group of the device showing that code
    cognitrix pair ADDRESS CODE --fresh    # join, replacing what's here with the group's
    cognitrix pair --status                # this device and its group

Pairing needs this install's sync port to itself: while Cognitrix runs here,
pair in its Settings › Devices instead. Once paired, start Cognitrix as usual
(``cognitrix --ui web`` on a server) and it keeps syncing.
"""
from __future__ import annotations

import asyncio
import socket
import sys
import time
from typing import Any

FINAL = ('joined', 'denied', 'failed', 'canceled')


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


def _port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(('0.0.0.0', port))
        except OSError:
            return True
    return False


def _print_status(status: dict[str, Any]) -> None:
    me = status.get('this') or {}
    print(f"This device: {me.get('name')} ({', '.join(me.get('addresses') or []) or 'no address yet'})")
    devices = [d for d in status.get('devices') or [] if not d.get('this') and not d.get('removed_at')]
    if not status.get('grouped'):
        print('Not in a device group yet. Run `cognitrix pair` here or on another device.')
        return
    if not devices:
        print('No other devices in the group yet.')
    for d in devices:
        print(f"- {d.get('name')} ({d.get('platform') or 'unknown'}): {'online' if d.get('online') else 'offline'}")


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
    known = {d['id'] for d in (await svc.status(user_id)).get('devices') or []}
    while time.monotonic() < deadline:
        for request in svc.pending_requests():
            print(f"\n{request.get('name')} ({request.get('platform') or 'unknown'}) wants to join from "
                  f"{request.get('address') or 'somewhere'}. Check number: {request.get('check')}")
            print('Allow it only if the other device shows the same check number.')
            allow = yes or (await asyncio.to_thread(input, 'Allow? [y/N] ')).strip().lower() in ('y', 'yes')
            svc.decide(request['id'], allow)
            if not allow:
                print('Not allowed.')
                return 1
            # Joined once the new device is listed (and its first sync started).
            while time.monotonic() < deadline:
                status = await svc.status(user_id)
                added = [d for d in status.get('devices') or [] if d['id'] not in known and not d.get('removed_at')]
                if added:
                    print(f"{added[0].get('name')} joined your device group.")
                    await asyncio.sleep(3)  # let the first exchange get going
                    return 0
                await asyncio.sleep(0.5)
        await asyncio.sleep(0.5)
    print('The code expired. Run `cognitrix pair` again for a new one.', file=sys.stderr)
    return 1


async def _join(svc: Any, user_id: str, address: str, code: str, fresh: bool) -> int:
    from cognitrix.devices.service import DeviceError

    try:
        await svc.start_join(user_id, address, code, fresh=fresh)
    except DeviceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    told = False
    while True:
        state = svc.join_status(user_id)
        if state.get('state') == 'waiting' and not told:
            told = True
            print(f"Asked {state.get('name') or address}. Check number: {state.get('check')}")
            print('Allow this device there if it shows the same check number.')
        if state.get('state') == 'finalizing' and state.get('waiting_for_runs'):
            print('Allowed. Waiting for task runs here to finish before replacing this install\'s data...')
        if state.get('state') in FINAL:
            break
        await asyncio.sleep(0.5)
    if state.get('state') != 'joined':
        print(state.get('message') or f"Not joined: {state.get('state')}.", file=sys.stderr)
        return 1
    print('Joined your device group. Syncing...')
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not svc.channels:
        await asyncio.sleep(0.5)
    svc.sync_now()
    await asyncio.sleep(3)
    print('Start Cognitrix here as usual (on a server: `cognitrix --ui web`) and it keeps syncing.')
    return 0


async def run(args: Any) -> int:
    from cognitrix.cli import main_assistant as cli_agent
    from cognitrix.cli.core import run_configuration
    from cognitrix.devices.service import DeviceError, service

    await run_configuration()
    try:
        user = await cli_agent.cli_owner(getattr(args, 'user', '') or '')
    except cli_agent.NoSuchUser:
        print(f'No account with the email {args.user}', file=sys.stderr)
        return 1
    user_id = cli_agent._key(user)  # noqa: SLF001
    if not user_id:
        print('This install has no account yet. Start Cognitrix once (`cognitrix --ui web`) and sign up first.',
              file=sys.stderr)
        return 1
    svc = service()
    if args.status:
        try:
            svc.db_path()
        except DeviceError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        _print_status(await svc.status(user_id))
        return 0
    if bool(args.address) != bool(args.code):
        print('Give both the address and the code the other device shows, or neither to show a code here.',
              file=sys.stderr)
        return 2
    port = svc._port()  # noqa: SLF001
    if _port_busy(port):
        print(f'Port {port} is in use: Cognitrix is probably running here. Pair in its Settings › Devices, '
              'or stop it and run this again.', file=sys.stderr)
        return 1
    await svc.start()
    try:
        if args.address:
            return await _join(svc, user_id, args.address, args.code, args.fresh)
        return await _show_code(svc, user_id, args.yes)
    finally:
        await svc.stop()


async def command(args: Any) -> None:
    code = await run(args)
    if code:
        sys.exit(code)
