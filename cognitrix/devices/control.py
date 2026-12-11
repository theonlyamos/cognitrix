"""``cognitrix pair`` against the Cognitrix that is already running here.

On a headless server Cognitrix runs as a service and holds this install's
device sync (identity.RunLock), so the pair command can't start its own. The
running app instead listens on 127.0.0.1 (a free port) for the few pairing
calls the command makes, and writes the port and a random token to
``control.json`` in the devices folder, readable by this account only: the
same folder holds the device's private key, so whoever can read the token
could pair the device anyway. The file is removed when the app stops.

Calls are JSON ``POST /call`` with ``{"op": ..., "email": ..., "args": {...}}``
and the token as a bearer header. The app finds the account in its own
database (``email`` empty: the install's owner), so the command never opens
one itself: a relative database path would point somewhere else from another
folder. A DeviceError comes back as ``{"error": message}`` with its status code.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

from cognitrix.devices import identity as ident

logger = logging.getLogger('cognitrix.devices.control')

FILE = 'control.json'
LOOPBACK = ('127.0.0.1', '::1')
# Joining, leaving and waiting for a code can each take a while: generous.
CALL_TIMEOUT_S = 120.0


class ControlServer:
    """In the running app: answers ``cognitrix pair`` (see the module docstring)."""

    def __init__(self, svc: Any, resolve: Any = None):
        self.svc = svc
        # email -> account id; tests give their own.
        self.resolve = resolve or owner_id
        self.token = ''
        self.port = 0
        self._runner = None

    @property
    def path(self) -> Path:
        return self.svc.home.folder() / FILE

    async def start(self) -> None:
        if self._runner is not None:
            return
        from aiohttp import web

        app = web.Application(client_max_size=64 * 1024)
        app.router.add_post('/call', self._call)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        await runner.setup()
        try:
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
        except OSError as exc:
            await runner.cleanup()
            logger.warning('`pair` from a terminal will not reach this app: %s', exc)
            return
        sockets = getattr(site._server, 'sockets', None) or []  # noqa: SLF001
        self.port = sockets[0].getsockname()[1] if sockets else 0
        self.token = secrets.token_urlsafe(32)
        self._runner = runner
        try:
            ident._write_private(self.path, {'port': self.port, 'token': self.token, 'pid': os.getpid()})  # noqa: SLF001
        except OSError as exc:
            logger.warning('`pair` from a terminal will not reach this app: %s', exc)

    async def stop(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()
        # Only our own file: a newer app may have written its own since.
        if self.token and read(self.svc.home.folder()).get('token') == self.token:
            with contextlib.suppress(OSError):
                self.path.unlink()
        self.token = ''

    async def _call(self, request):
        from aiohttp import web

        if request.remote not in LOOPBACK:
            return web.json_response({'error': 'Only from this machine.'}, status=403)
        given = request.headers.get('Authorization', '').removeprefix('Bearer ').strip()
        if not self.token or not hmac.compare_digest(given.encode(), self.token.encode()):
            return web.json_response({'error': 'Not allowed.'}, status=401)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({'error': 'Not JSON.'}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get('args', {}), dict):
            return web.json_response({'error': 'Bad call.'}, status=400)
        from cognitrix.devices.service import DeviceError

        try:
            user = await self.resolve(str(body.get('email') or ''))
            result = await self.run(str(body.get('op') or ''), user, body.get('args') or {})
        except DeviceError as exc:
            return web.json_response({'error': str(exc)}, status=exc.status)
        return web.json_response({'result': result})

    async def run(self, op: str, user: str, args: dict[str, Any]) -> Any:
        from cognitrix.devices.service import DeviceError

        svc = self.svc
        if not user:
            raise DeviceError('Say whose device group this is.', 400)
        if op == 'status':
            return await svc.status(user)
        if op == 'ping':
            return {'version': 1}
        # Everything else acts on the group: only its owner.
        svc._check_owner(user)  # noqa: SLF001
        if op == 'make_code':
            return await svc.make_code(user)
        if op == 'cancel_codes':
            await svc.cancel_codes(_opt(args, 'invite'))
            return None
        if op == 'requests':
            return svc.pending_requests()
        if op == 'decide':
            svc.decide(str(args.get('id') or ''), bool(args.get('allow')), _opt(args, 'invite'))
            return None
        if op == 'start_join':
            return await svc.start_join(user, str(args.get('address') or ''), str(args.get('code') or ''),
                                        fresh=bool(args.get('fresh')))
        if op == 'join_status':
            return svc.join_status(user)
        if op == 'cancel_join':
            svc.cancel_join(user, _opt(args, 'join'))
            return None
        if op == 'leave':
            return await svc.leave(user, _opt(args, 'group'))
        if op == 'sync_now':
            svc.sync_now()
            return None
        raise DeviceError(f'Unknown call: {op}', 404)


def _opt(args: dict[str, Any], name: str) -> str | None:
    value = args.get(name)
    return None if value is None else str(value)


async def owner_id(email: str) -> str:
    """The account a pair command acts for, from this app's own database."""
    from cognitrix.cli import main_assistant as cli_agent
    from cognitrix.devices.service import DeviceError

    try:
        user = await cli_agent.cli_owner(email)
    except cli_agent.NoSuchUser as exc:
        raise DeviceError(f'No account with the email {email}', 404) from exc
    user_id = cli_agent._key(user)  # noqa: SLF001
    if not user_id:
        raise DeviceError('This install has no account yet. Open Cognitrix and sign up first.', 409)
    return str(user_id)


def read(folder: Path) -> dict[str, Any]:
    """What the running app wrote, or {} (none running, or one from before this)."""
    try:
        data = json.loads((folder / FILE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get('port'), int) or not data.get('token'):
        return {}
    return data


class ControlClient:
    """In ``cognitrix pair``: calls the running app."""

    def __init__(self, info: dict[str, Any], email: str = ''):
        self.url = f"http://127.0.0.1:{int(info['port'])}/call"
        self.token = str(info['token'])
        self.email = str(email)

    async def call(self, op: str, **args: Any) -> Any:
        import aiohttp

        from cognitrix.devices.service import DeviceError

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=CALL_TIMEOUT_S)) as http:
                async with http.post(self.url, json={'op': op, 'email': self.email, 'args': args},
                                     headers={'Authorization': f'Bearer {self.token}'}) as resp:
                    body = await resp.json(content_type=None)
                    status = resp.status
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise DeviceError(f"Couldn't reach the Cognitrix running here ({exc}).", 503) from exc
        if not isinstance(body, dict):
            raise DeviceError('The Cognitrix running here gave an answer this command does not understand.', 502)
        if status >= 400 or 'error' in body:
            raise DeviceError(str(body.get('error') or f'Failed ({status}).'), status)
        return body.get('result')
