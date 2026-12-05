"""Running device sync: the port other devices reach, connections to the
group's other devices, pairing, and what Settings › Devices shows.

One ``DeviceSync`` per process that serves the app (the web/desktop engine);
``service()`` returns it. The task worker never runs one: its writes are still
noticed by the database triggers and go out from here.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import platform as _platform
import secrets
import time
from typing import Any

from cognitrix.devices import identity as ident
from cognitrix.devices import routes, wire
from cognitrix.devices.engine import Engine
from cognitrix.devices.tables import DEVICES_TABLE

logger = logging.getLogger('cognitrix.devices')

HELLO_APP = 'cognitrix-devices'
DISCOVER_ASK = b'cognitrix-devices?'
CODE_TTL_S = 600
APPROVE_WAIT_S = 600
BAD_TRIES = 10
BAD_WINDOW_S = 600
BATCH = 200
CAPTURE_EVERY_S = 1.0
DIAL_EVERY_S = 10.0
CONNECT_TIMEOUT_S = 5.0


def _now() -> str:
    return time.strftime('%Y-%m-%d %H:%M:%S')


def _version() -> str:
    try:
        from cognitrix.config import VERSION

        return str(VERSION)
    except Exception:  # noqa: BLE001
        return ''


class DeviceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class DeviceSync:
    def __init__(self, db_path: str | None = None, *, host: str | None = None, port: int | None = None,
                 home: ident.Home | None = None):
        self._db_path = db_path
        self.home = home or ident.home()
        self.host = host if host is not None else os.environ.get('COGNITRIX_DEVICES_HOST', '0.0.0.0')
        self.port_wanted = port
        self.port = 0
        self.engine: Engine | None = None
        self.unavailable = ''
        self.listen_error = ''
        self.lock = asyncio.Lock()
        self.channels: dict[str, wire.Channel] = {}
        self.peer_vectors: dict[str, dict[str, int]] = {}
        self.routes_used: dict[str, str] = {}
        self.next_try: dict[str, float] = {}
        self.fails: dict[str, int] = {}
        self.last_error: dict[str, str] = {}
        self.codes: dict[str, float] = {}
        self.bad_tries: list[float] = []
        self.requests: dict[str, dict[str, Any]] = {}
        self.join: dict[str, Any] = {}
        self._tasks: list[asyncio.Task] = []
        self._runner = None
        self._udp = None
        self._wake = asyncio.Event()
        self._started = False

    # -- life ------------------------------------------------------------------

    def db_path(self) -> str:
        if self._db_path:
            return self._db_path
        from odbms import DBMS

        database = DBMS.Database
        if getattr(database, 'dbms', '') != 'sqlite':
            raise DeviceError('Device sync needs the built-in SQLite database for now; '
                              'this install uses another database.', 409)
        path = str((getattr(database, 'config', {}) or {}).get('database') or '')
        if not path or path == ':memory:':
            raise DeviceError('Device sync needs a database file.', 409)
        return path

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            self.db_path()
        except DeviceError as exc:
            self.unavailable = str(exc)
            return
        group = self.home.group()
        if group and not group.get('removed'):
            await self._enable(group)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(BaseException):
                await task
        self._tasks.clear()
        for channel in list(self.channels.values()):
            await channel.close()
        self.channels.clear()
        await self._stop_listener()
        self._started = False

    def _settings(self) -> dict[str, Any]:
        return self.home.settings()

    def _port(self) -> int:
        if self.port_wanted is not None:
            return self.port_wanted
        env = os.environ.get('COGNITRIX_DEVICES_PORT', '').strip()
        if env.isdigit():
            return int(env)
        saved = self._settings().get('port')
        return int(saved) if isinstance(saved, int) and 0 < saved < 65536 else routes.DEFAULT_PORT

    def my_addresses(self) -> list[str]:
        port = self.port or self._port()
        return routes.own_addresses(port, str(self._settings().get('public_address') or ''))

    async def _enable(self, group: dict[str, Any]) -> None:
        me = self.home.identity()
        self.engine = Engine(self.db_path(), me.id, str(group.get('owner') or ''))
        await asyncio.to_thread(self.engine.setup)
        await self._start_listener()
        await self._publish_self()
        if not any(t for t in self._tasks if not t.done()):
            self._tasks = [asyncio.create_task(self._capture_loop()), asyncio.create_task(self._dial_loop())]

    async def _publish_self(self) -> None:
        me = self.home.identity()
        values = {'name': me.name, 'public_key': me.public_key, 'platform': _platform.system() or '',
                  'version': _version(), 'addresses': self.my_addresses()}
        existing = {d['id']: d for d in await asyncio.to_thread(self.engine.devices)}
        row = existing.get(me.id)
        if row is None:
            values['added_at'] = _now()
        elif all((row.get(k) if k != 'addresses' else row.get('addresses')) == v for k, v in values.items()):
            return
        await asyncio.to_thread(self.engine.put_device, me.id, **values)
        self._wake.set()

    # -- listener ----------------------------------------------------------------

    async def _start_listener(self) -> None:
        if self._runner is not None:
            return
        from aiohttp import web

        app = web.Application(client_max_size=wire.MAX_MESSAGE)
        app.router.add_get('/hello', self._hello)
        app.router.add_get('/sync', self._ws_sync)
        app.router.add_get('/pair', self._ws_pair)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, self.host, self._port())
            await site.start()
        except OSError as exc:
            await runner.cleanup()
            self.listen_error = (f"Other devices can't reach this one: port {self._port()} is in use "
                                 f'or not allowed ({exc.strerror or exc}).')
            logger.warning(self.listen_error)
            return
        self._runner = runner
        self.listen_error = ''
        sockets = getattr(site._server, 'sockets', None) or []  # noqa: SLF001
        self.port = sockets[0].getsockname()[1] if sockets else self._port()
        await self._start_discovery_answer()

    async def _stop_listener(self) -> None:
        if self._udp is not None:
            self._udp.close()
            self._udp = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _start_discovery_answer(self) -> None:
        service = self

        class Answer(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                if data.strip() != DISCOVER_ASK:
                    return
                with contextlib.suppress(Exception):
                    self.transport.sendto(json.dumps(service._hello_body()).encode('utf-8'), addr)

        loop = asyncio.get_running_loop()
        try:
            transport, _ = await loop.create_datagram_endpoint(Answer, local_addr=(self.host, self.port),
                                                               allow_broadcast=True)
            self._udp = transport
        except OSError as exc:
            logger.info('Devices on this network can\'t find this one by asking (%s)', exc)

    def _hello_body(self) -> dict[str, Any]:
        me = self.home.identity()
        group = self.home.group()
        return {'app': HELLO_APP, 'device': me.id, 'name': me.name, 'port': self.port, 'version': _version(),
                'pairing': bool(self._open_codes()), 'grouped': bool(group and not group.get('removed'))}

    async def _hello(self, request):
        from aiohttp import web

        return web.json_response(self._hello_body())

    async def _ws_sync(self, request):
        from aiohttp import web

        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=wire.MAX_MESSAGE)
        await ws.prepare(request)
        group = self.home.group()
        if self.engine is None or not group or group.get('removed'):
            await ws.send_str(json.dumps({'t': 'refused', 'code': 'not_grouped', 'message': 'Not in a group.'}))
            await ws.close()
            return ws
        members = {d['id']: d for d in await asyncio.to_thread(self.engine.devices)}
        try:
            channel = await wire.accept_sync(ws, self.home.identity(), group['id'], members)
        except (TimeoutError, wire.WireError) as exc:
            logger.info('Refused a sync connection: %s', exc)
            await ws.close()
            return ws
        await self._session(channel, initiator=False)
        return ws

    # -- sync sessions -------------------------------------------------------------

    async def _session(self, channel: wire.Channel, initiator: bool) -> None:
        peer = str(channel.peer.get('device'))
        me = self.home.identity().id
        current = self.channels.get(peer)
        if current is not None:
            # One connection per pair: keep the one the lower device id opened.
            mine_wins = (me < peer) == initiator
            if not mine_wins:
                await channel.close()
                return
            await current.close()
        self.channels[peer] = channel
        self.fails[peer] = 0
        self.last_error.pop(peer, None)
        self._remember(peer, synced=False)
        try:
            await channel.send({'t': 'have', 'v': await asyncio.to_thread(self.engine.vector),
                                'needs': await asyncio.to_thread(self.engine.needs)})
            while True:
                msg = await channel.recv()
                if msg is None:
                    break
                await self._handle(peer, channel, msg)
        except (wire.WireError, ConnectionError, asyncio.CancelledError, RuntimeError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.info('Sync with %s ended: %s', peer, exc)
        finally:
            if self.channels.get(peer) is channel:
                self.channels.pop(peer, None)
            await channel.close()

    async def _handle(self, peer: str, channel: wire.Channel, msg: dict[str, Any]) -> None:
        kind = msg.get('t')
        if kind == 'have':
            vector = _vector(msg.get('v'))
            self.peer_vectors[peer] = vector
            await self._send_missing(peer, channel, vector)
            await self._send_full(channel, msg.get('needs'))
            await channel.send({'t': 'caught_up'})
        elif kind == 'entries':
            items = msg.get('items') if isinstance(msg.get('items'), list) else []
            async with self.lock:
                fresh, needs = await asyncio.to_thread(self.engine.apply, items)
            if needs:
                await channel.send({'t': 'need', 'items': [list(n) for n in needs]})
            await channel.send({'t': 'ack', 'v': await asyncio.to_thread(self.engine.vector)})
            self._remember(peer, synced=True)
            if fresh:
                await self._push(fresh)
                await self._after_apply(fresh)
        elif kind == 'need':
            await self._send_full(channel, msg.get('items'))
        elif kind in ('ack', 'caught_up'):
            if kind == 'ack':
                self.peer_vectors[peer] = _vector(msg.get('v'))
            self._remember(peer, synced=True)

    async def _send_missing(self, peer: str, channel: wire.Channel, vector: dict[str, int]) -> None:
        sent = dict(vector)
        while True:
            items = await asyncio.to_thread(self.engine.entries_after, sent, BATCH, peer)
            if not items:
                return
            await channel.send({'t': 'entries', 'items': items})
            for item in items:
                sent[item['o']] = max(sent.get(item['o'], 0), item['s'])
            if len(items) < BATCH:
                return

    async def _send_full(self, channel: wire.Channel, needs: Any) -> None:
        out = []
        for need in needs if isinstance(needs, list) else []:
            if isinstance(need, list | tuple) and len(need) == 3:
                entry = await asyncio.to_thread(self.engine.full_entry, *(str(x) for x in need))
                if entry:
                    out.append(entry)
        if out:
            await channel.send({'t': 'entries', 'items': out})

    async def _push(self, entries: list[dict[str, Any]]) -> None:
        for peer, channel in list(self.channels.items()):
            items = [e for e in entries if e['o'] != peer]
            if not items:
                continue
            try:
                for start in range(0, len(items), BATCH):
                    await channel.send({'t': 'entries', 'items': items[start:start + BATCH]})
            except Exception as exc:  # noqa: BLE001 - the session loop notices the drop
                logger.info('Could not send changes to %s: %s', peer, exc)

    async def _after_apply(self, entries: list[dict[str, Any]]) -> None:
        tables = {e['t'] for e in entries}
        if DEVICES_TABLE in tables:
            await self._check_still_member()
            for row in await asyncio.to_thread(self.engine.devices):
                if row.get('removed_at') and row['id'] in self.channels:
                    await self.channels.pop(row['id']).close()
        try:
            from cognitrix.devices import hooks

            await hooks.changed(tables, entries)
        except Exception:  # noqa: BLE001
            logger.exception('Could not refresh after synced changes')

    async def _check_still_member(self) -> None:
        me = self.home.identity().id
        for row in await asyncio.to_thread(self.engine.devices):
            if row['id'] == me and row.get('removed_at'):
                await self._removed()

    async def _removed(self) -> None:
        group = self.home.group()
        if group and not group.get('removed'):
            group['removed'] = int(time.time())
            self.home.save_group(group)
            logger.warning('This device was removed from its device group; it no longer syncs.')
        for channel in list(self.channels.values()):
            await channel.close()

    def _remember(self, peer: str, synced: bool) -> None:
        settings = self._settings()
        peers = settings.setdefault('peers', {})
        info = peers.setdefault(peer, {})
        info['seen_at'] = int(time.time())
        if synced:
            info['synced_at'] = int(time.time())
        route = self.routes_used.get(peer)
        if route:
            info['route'] = route
        self.home.save_settings(settings)

    async def _capture_loop(self) -> None:
        while True:
            try:
                async with self.lock:
                    entries = await asyncio.to_thread(self.engine.capture)
                if entries:
                    await self._push(entries)
                    if any(e['t'] == DEVICES_TABLE for e in entries):
                        self._wake.set()
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception('Could not collect changes to sync')
            await asyncio.sleep(CAPTURE_EVERY_S)

    async def _dial_loop(self) -> None:
        while True:
            try:
                await self.dial_all()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception('Could not reach the other devices')
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), DIAL_EVERY_S)

    async def dial_all(self, force: bool = False) -> None:
        group = self.home.group()
        if self.engine is None or not group or group.get('removed'):
            return
        me = self.home.identity().id
        now = time.time()
        for row in await asyncio.to_thread(self.engine.devices):
            peer = row['id']
            if peer == me or row.get('removed_at') or peer in self.channels:
                continue
            if not force and self.next_try.get(peer, 0) > now:
                continue
            asyncio.create_task(self._dial(row, group))

    def _addresses_for(self, row: dict[str, Any]) -> list[str]:
        learned = (self._settings().get('routes') or {}).get(row['id']) or []
        used = self.routes_used.get(row['id'])
        out = routes.ordered(list(row.get('addresses') or []) + list(learned))
        if used in out:
            out.remove(used)
            out.insert(0, used)
        return out

    async def _dial(self, row: dict[str, Any], group: dict[str, Any]) -> None:
        import aiohttp

        peer = row['id']
        self.next_try[peer] = time.time() + 3600  # one attempt at a time
        error = 'No address to reach it at yet.'
        for address in self._addresses_for(row):
            if peer in self.channels:
                return
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S))
            try:
                ws = await session.ws_connect(routes.url(address, '/sync'), heartbeat=30,
                                              max_msg_size=wire.MAX_MESSAGE, autoping=True)
                channel = await wire.dial_sync(ws, self.home.identity(), group['id'], row)
            except wire.WireError as exc:
                await session.close()
                if exc.code == 'removed':
                    await self._removed()
                    return
                error = str(exc)
                continue
            except Exception as exc:  # noqa: BLE001 - try the next address
                await session.close()
                error = f"Couldn't reach {address} ({type(exc).__name__})."
                continue
            self.routes_used[peer] = address
            try:
                await self._session(channel, initiator=True)
            finally:
                await session.close()
                self.next_try[peer] = time.time() + 1
            return
        fails = self.fails.get(peer, 0) + 1
        self.fails[peer] = fails
        self.last_error[peer] = error
        self.next_try[peer] = time.time() + min(300, 5 * 2 ** min(fails, 6))

    # -- pairing: this device shows a code -----------------------------------------

    def _open_codes(self) -> list[str]:
        now = time.time()
        for code, expires in list(self.codes.items()):
            if expires < now:
                self.codes.pop(code, None)
        return list(self.codes)

    def _check_owner(self, user_id: str) -> None:
        group = self.home.group()
        if group and not group.get('removed') and str(group.get('owner')) != str(user_id):
            raise DeviceError("This device's group belongs to another person on it.", 403)

    async def make_code(self, user_id: str) -> dict[str, Any]:
        self._check_owner(user_id)
        from cognitrix.computer.paired import new_code

        group = self.home.group()
        if not group or group.get('removed'):
            if group and group.get('removed'):
                await self._teardown()
            group = self.home.new_group(str(user_id))
            await self._enable(group)
            await asyncio.to_thread(self.engine.snapshot)
        else:
            await self._enable(group)
        if self._runner is None:
            raise DeviceError(self.listen_error or "Other devices can't reach this one.", 409)
        code = new_code()
        self.codes = {code: time.time() + CODE_TTL_S}  # one open code at a time
        return {'code': code, 'expires_in': CODE_TTL_S, 'addresses': self.my_addresses(), 'port': self.port,
                'name': self.home.identity().name}

    def cancel_codes(self) -> None:
        self.codes.clear()

    async def _ws_pair(self, request):
        from aiohttp import web

        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=wire.MAX_MESSAGE)
        await ws.prepare(request)
        now = time.time()
        self.bad_tries = [t for t in self.bad_tries if t > now - BAD_WINDOW_S]
        codes = self._open_codes()
        if not codes or self.engine is None:
            await ws.send_str(json.dumps({'t': 'refused', 'code': 'no_code',
                                          'message': 'This device has no pairing code open. Make one there first.'}))
            await ws.close()
            return ws
        try:
            pairing, used = await wire.accept_pair(ws, self.home.identity(), codes)
        except (TimeoutError, wire.WireError) as exc:
            if isinstance(exc, wire.WireError) and exc.code == 'code':
                self.bad_tries.append(now)
                if len(self.bad_tries) >= BAD_TRIES:
                    self.codes.clear()  # too many wrong codes: make a new one
            await ws.close()
            return ws
        self.codes.pop(used, None)
        request_id = secrets.token_hex(8)
        decided: asyncio.Future = asyncio.get_running_loop().create_future()
        peer = pairing.peer
        self.requests[request_id] = {
            'id': request_id, 'device': peer.get('device'), 'name': str(peer.get('name') or '')[:60],
            'platform': str(peer.get('platform') or '')[:40], 'version': str(peer.get('version') or '')[:40],
            'check': pairing.check, 'at': int(now), 'future': decided,
            'address': request.remote or '',
        }
        try:
            approved = await asyncio.wait_for(asyncio.shield(decided), APPROVE_WAIT_S)
        except TimeoutError:
            approved = False
        finally:
            self.requests.pop(request_id, None)
        try:
            if not approved:
                await pairing.channel.send({'t': 'denied'})
                return ws
            addresses = [routes.clean(a) for a in peer.get('addresses') or [] if isinstance(a, str)][:8]
            await asyncio.to_thread(
                self.engine.put_device, peer['device'], name=str(peer.get('name') or '')[:60],
                public_key=peer['pub'], platform=str(peer.get('platform') or '')[:40],
                version=str(peer.get('version') or '')[:40], addresses=[a for a in addresses if a],
                added_at=_now(), added_by=self.home.identity().id, removed_at=None, removed_by=None)
            async with self.lock:
                await asyncio.to_thread(self.engine.capture)
            group = self.home.group()
            await pairing.channel.send({'t': 'welcome', 'group': group['id'],
                                        'devices': await asyncio.to_thread(self.engine.devices)})
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pairing.channel.recv(), 30)
            self._wake.set()
        finally:
            await pairing.channel.close()
        return ws

    def pending_requests(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in r.items() if k != 'future'} for r in self.requests.values()]

    def decide(self, request_id: str, allow: bool) -> None:
        req = self.requests.get(request_id)
        if not req:
            raise DeviceError('That request is gone. Ask the other device to try again.', 404)
        if not req['future'].done():
            req['future'].set_result(bool(allow))

    # -- pairing: this device joins with a code --------------------------------------

    async def start_join(self, user_id: str, address: str, code: str, fresh: bool = False) -> dict[str, Any]:
        from cognitrix.computer.paired import normalize_code

        group = self.home.group()
        if group and not group.get('removed'):
            raise DeviceError('This device is already in a device group. Leave it first.', 409)
        address = routes.clean(address)
        code = normalize_code(code)
        if not address:
            raise DeviceError("That address doesn't look right. Use the one the other device shows.")
        if not code:
            raise DeviceError('The code has 8 letters and numbers, like ABCD-2345.')
        self.db_path()
        if self.join.get('state') in ('connecting', 'waiting'):
            raise DeviceError('A pairing is already under way.', 409)
        self.join = {'state': 'connecting', 'address': address, 'at': int(time.time())}
        task = asyncio.create_task(self._join(user_id, address, code, fresh))
        self.join['task'] = task
        return self.join_status()

    def join_status(self) -> dict[str, Any]:
        return {k: v for k, v in self.join.items() if k != 'task'}

    def cancel_join(self) -> None:
        task = self.join.get('task')
        if task and not task.done():
            task.cancel()
        self.join = {}

    async def _join(self, user_id: str, address: str, code: str, fresh: bool) -> None:
        import aiohttp

        me = self.home.identity()
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S))
        try:
            ws = await session.ws_connect(routes.url(address, '/pair'), heartbeat=30, max_msg_size=wire.MAX_MESSAGE)
            pairing = await wire.dial_pair(ws, me, code, {
                'platform': _platform.system() or '', 'version': _version(),
                'addresses': routes.own_addresses(self._port(), str(self._settings().get('public_address') or ''))})
            self.join.update(state='waiting', check=pairing.check, name=str(pairing.peer.get('name') or '')[:60])
            answer = await asyncio.wait_for(pairing.channel.recv(), APPROVE_WAIT_S + 30)
            if not answer or answer.get('t') != 'welcome':
                self.join.update(state='denied', message='The other device said no.')
                return
            devices = answer.get('devices') if isinstance(answer.get('devices'), list) else []
            inviter = str(pairing.peer.get('device'))
            if not any(isinstance(d, dict) and d.get('id') == me.id for d in devices):
                self.join.update(state='failed', message='The other device sent an unexpected answer.')
                return
            if self.home.group() or self.engine is not None:
                # A removed device joining a group: nothing of the old group's
                # log or members may reach the new one.
                await self._forget_group()
            engine = Engine(self.db_path(), me.id, str(user_id))
            await asyncio.to_thread(engine.setup)
            if fresh:
                await asyncio.to_thread(engine.drop_owned)
            for row in devices:
                if not isinstance(row, dict) or not row.get('id') or not row.get('public_key'):
                    continue
                if ident.device_id_for(str(row['public_key'])) != row['id']:
                    continue
                fields = {k: row.get(k) for k in ('name', 'public_key', 'platform', 'version', 'addresses',
                                                  'added_at', 'added_by', 'removed_at', 'removed_by')}
                await asyncio.to_thread(engine.put_device, row['id'], **fields)
            settings = self._settings()
            settings.setdefault('routes', {})[inviter] = [address]
            self.home.save_settings(settings)
            self.home.save_group({'id': str(answer.get('group')), 'owner': str(user_id), 'joined_at': int(time.time())})
            await asyncio.to_thread(engine.snapshot)
            with contextlib.suppress(Exception):
                await pairing.channel.send({'t': 'joined'})
            await pairing.channel.close()
            await self._enable(self.home.group())
            self.routes_used[inviter] = address
            self.join.update(state='joined', message='')
            self._wake.set()
        except asyncio.CancelledError:
            self.join.update(state='canceled')
            raise
        except wire.WireError as exc:
            self.join.update(state='failed', message=str(exc))
        except TimeoutError:
            self.join.update(state='failed', message='No answer from the other device in time.')
        except Exception as exc:  # noqa: BLE001
            logger.info('Pairing with %s failed: %s', address, exc)
            self.join.update(state='failed', message=f"Couldn't reach {address}. Check the address, and that "
                                                     'Cognitrix is open there with the code showing.')
        finally:
            await session.close()

    # -- managing the group ------------------------------------------------------------

    async def remove(self, user_id: str, device_id: str) -> None:
        self._check_owner(user_id)
        if self.engine is None:
            raise DeviceError('This device is not in a device group.', 409)
        me = self.home.identity().id
        if device_id == me:
            raise DeviceError('To take this device out, use Leave the group.')
        rows = {d['id']: d for d in await asyncio.to_thread(self.engine.devices)}
        if device_id not in rows:
            raise DeviceError('No such device in the group.', 404)
        await asyncio.to_thread(self.engine.put_device, device_id, removed_at=_now(), removed_by=me)
        channel = self.channels.pop(device_id, None)
        if channel:
            await channel.close()
        self._wake.set()

    async def leave(self, user_id: str) -> None:
        self._check_owner(user_id)
        if self.engine is not None:
            me = self.home.identity().id
            await asyncio.to_thread(self.engine.put_device, me, removed_at=_now(), removed_by=me)
            async with self.lock:
                entries = await asyncio.to_thread(self.engine.capture)
            if entries:
                await self._push(entries)
                await asyncio.sleep(0.5)
        await self._teardown()

    async def _teardown(self) -> None:
        await self._forget_group()
        await self._stop_listener()

    async def _forget_group(self) -> None:
        """Stop syncing and drop every trace of the current (or removed) group's
        bookkeeping: its log, device rows, routes. The data itself stays."""
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        for channel in list(self.channels.values()):
            await channel.close()
        self.channels.clear()
        if self.engine is not None:
            await asyncio.to_thread(self.engine.teardown)
        else:
            await asyncio.to_thread(Engine(self.db_path(), self.home.identity().id, '').teardown)
        self.engine = None
        self.home.leave_group()
        settings = self._settings()
        settings.pop('routes', None)
        settings.pop('peers', None)
        self.home.save_settings(settings)

    async def update_this(self, user_id: str, name: str | None = None, public_address: str | None = None) -> None:
        self._check_owner(user_id)
        if name is not None:
            self.home.rename(name)
        if public_address is not None:
            settings = self._settings()
            cleaned = routes.clean(public_address) if public_address.strip() else ''
            if public_address.strip() and not cleaned:
                raise DeviceError("That address doesn't look right.")
            settings['public_address'] = cleaned
            self.home.save_settings(settings)
        if self.engine is not None:
            await self._publish_self()

    def sync_now(self) -> None:
        self.next_try.clear()
        self._wake.set()

    # -- finding devices to pair with --------------------------------------------------

    async def find(self) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        me = self.home.identity().id
        for item in await _ask_network(self._port()) + await _ask_tailnet(self._port()):
            if item.get('device') and item['device'] != me:
                found.setdefault(item['device'], item)
        return sorted(found.values(), key=lambda x: (not x.get('pairing'), str(x.get('name')).lower()))

    # -- status ----------------------------------------------------------------------

    async def status(self, user_id: str | None = None) -> dict[str, Any]:
        me = self.home.identity()
        group = self.home.group()
        out: dict[str, Any] = {
            'this': {'id': me.id, 'name': me.name, 'addresses': self.my_addresses() if self._runner else [],
                     'port': self.port or self._port(), 'public_address': self._settings().get('public_address', '')},
            'unavailable': self.unavailable, 'listen_error': self.listen_error,
            'grouped': bool(group and not group.get('removed')), 'removed': bool(group and group.get('removed')),
            'mine': bool(not group or group.get('removed') or user_id is None
                         or str(group.get('owner')) == str(user_id)),
            'devices': [], 'requests': self.pending_requests(), 'join': self.join_status(),
            'code_open': bool(self._open_codes()),
        }
        if self.engine is None:
            return out
        peers = self._settings().get('peers') or {}
        stats = await asyncio.to_thread(self.engine.stats)
        out['to_collect'] = stats['dirty']
        for row in await asyncio.to_thread(self.engine.devices):
            info = peers.get(row['id']) or {}
            item = {k: row.get(k) for k in ('id', 'name', 'platform', 'version', 'added_at', 'removed_at')}
            item['this'] = row['id'] == me.id
            item['online'] = row['id'] in self.channels
            item['synced_at'] = info.get('synced_at')
            item['route'] = self.routes_used.get(row['id']) or info.get('route') or ''
            item['error'] = '' if item['online'] else self.last_error.get(row['id'], '')
            vector = self.peer_vectors.get(row['id'])
            item['to_send'] = (await asyncio.to_thread(self.engine.waiting_for, vector)) if vector is not None \
                and not item['this'] else None
            out['devices'].append(item)
        out['devices'].sort(key=lambda d: (not d['this'], bool(d['removed_at']), str(d['name']).lower()))
        return out


def _vector(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {str(k): int(v) for k, v in value.items() if isinstance(v, int)}


async def _ask_network(port: int) -> list[dict[str, Any]]:
    """Ask the local network who runs Cognitrix devices (UDP broadcast)."""
    loop = asyncio.get_running_loop()
    answers: list[dict[str, Any]] = []

    class Ask(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            try:
                body = json.loads(data)
            except ValueError:
                return
            if isinstance(body, dict) and body.get('app') == HELLO_APP:
                answers.append({'device': str(body.get('device') or ''), 'name': str(body.get('name') or '')[:60],
                                'address': f"{addr[0]}:{int(body.get('port') or port)}", 'via': 'network',
                                'pairing': bool(body.get('pairing')), 'version': str(body.get('version') or '')})

    try:
        transport, _ = await loop.create_datagram_endpoint(Ask, local_addr=('0.0.0.0', 0), allow_broadcast=True)
    except OSError:
        return []
    try:
        for target in ('255.255.255.255', '<broadcast>'):
            with contextlib.suppress(OSError):
                transport.sendto(DISCOVER_ASK, (target, port))
        await asyncio.sleep(1.5)
    finally:
        transport.close()
    return answers


async def _ask_tailnet(port: int) -> list[dict[str, Any]]:
    import aiohttp

    try:
        from cognitrix.computer.paired.tailnet import machines

        known = await asyncio.to_thread(machines, True)
    except Exception:  # noqa: BLE001
        return []
    targets = [m for m in known if m.get('online') and not m.get('me') and (m.get('dns') or m.get('ips'))][:64]

    async def one(http, machine) -> dict[str, Any] | None:
        address = f"{machine.get('dns') or machine['ips'][0]}:{port}"
        try:
            async with http.get(routes.http_url(address, '/hello')) as resp:
                body = await resp.json(content_type=None)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(body, dict) or body.get('app') != HELLO_APP:
            return None
        return {'device': str(body.get('device') or ''), 'name': str(body.get('name') or machine['name'])[:60],
                'address': address, 'via': 'tailscale', 'pairing': bool(body.get('pairing')),
                'version': str(body.get('version') or '')}

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as http:
        results = await asyncio.gather(*(one(http, m) for m in targets))
    return [r for r in results if r]


_service: DeviceSync | None = None


def service() -> DeviceSync:
    global _service
    if _service is None:
        _service = DeviceSync()
    return _service
