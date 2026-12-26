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

from cognitrix.devices import calls, routes, sealed, wire
from cognitrix.devices import identity as ident
from cognitrix.devices.automation_budget import BudgetRequests, BudgetUnavailable, handoff, prepare_group
from cognitrix.devices.engine import Engine
from cognitrix.devices.tables import DEVICES_TABLE

logger = logging.getLogger('cognitrix.devices')

HELLO_APP = 'cognitrix-devices'
DISCOVER_ASK = b'cognitrix-devices?'
CODE_TTL_S = 600
APPROVE_WAIT_S = 600
LEAVE_ACK_WAIT_S = 10
LEAVE_RECONNECT_S = 2
BAD_TRIES = 10
BAD_WINDOW_S = 600
BATCH = 200
CAPTURE_EVERY_S = 1.0
COMPACT_EVERY_S = 300.0
CALL_SYNC_TIMEOUT_S = 30.0
DIAL_EVERY_S = 10.0
CONNECT_TIMEOUT_S = 5.0
# Give peers a chance to deliver schedule claims made while we were down.
# A disconnected installation must still be able to work offline.
SCHEDULER_CATCHUP_S = 30.0
MAX_ACTIVE_CATCHUP_S = 600.0


def _now() -> str:
    return time.strftime('%Y-%m-%d %H:%M:%S')


ROLES = ('server', 'desktop')
FORMS = ('laptop', 'desktop', 'unknown')


def device_role() -> str:
    """COGNITRIX_DEVICE_ROLE when it is 'server' or 'desktop' (say, a laptop
    running `cognitrix --ui web` for development that isn't the server);
    else 'desktop' in the desktop app (cognitrix/desktop.py sets
    COGNITRIX_DESKTOP), else 'server': the group's usual device."""
    override = os.environ.get('COGNITRIX_DEVICE_ROLE', '').strip().lower()
    if override in ROLES:
        return override
    return 'desktop' if os.environ.get('COGNITRIX_DESKTOP') == '1' else 'server'


def device_form(role: str | None = None) -> str:
    """A guess at the machine's shape, for its icon: 'laptop' when it has a
    battery, 'desktop' when it reports none, 'unknown' on a server or when
    it can't tell (psutil missing, no battery support on this platform).
    A desktop with a UPS can read as a laptop; a laptop without battery
    support reads as a desktop."""
    if (role or device_role()) == 'server':
        return 'unknown'
    try:
        import psutil

        battery = psutil.sensors_battery()
    except Exception:  # noqa: BLE001 - only an icon hint
        return 'unknown'
    return 'laptop' if battery is not None else 'desktop'


def _clean(value: Any, allowed: tuple[str, ...]) -> str:
    """A role or form another device sent: one this version knows, else ''."""
    value = str(value or '')
    return value if value in allowed else ''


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


class _ChannelExchange:
    """Ordered requests and receipts on one connection, including its handshake."""

    def __init__(self):
        self.greeted = asyncio.Event()
        self.vector: dict[str, int] = {}
        self.pending = 0
        self.delivered = asyncio.Event()
        self.leave_task: asyncio.Task | None = None
        self.departure: tuple[str, int] | None = None


class DeviceSync:
    def __init__(self, db_path: str | None = None, *, host: str | None = None, port: int | None = None,
                 home: ident.Home | None = None):
        self._db_path = db_path
        self.home = home or ident.home()
        # This device's group keys (devices/sealed.py), beside its identity.
        self.keyring = sealed.Keyring(self.home.folder())
        self.host = host if host is not None else os.environ.get('COGNITRIX_DEVICES_HOST', '0.0.0.0')
        self.port_wanted = port
        self.port = 0
        self.engine: Engine | None = None
        self.unavailable = ''
        self.listen_error = ''
        self.lock = asyncio.Lock()
        self.channels: dict[str, wire.Channel] = {}
        # session id -> executing device, unique turn token, monotonic expiry
        self.turn_claims: dict[str, tuple[str, str, float]] = {}
        self.local_turns: set[str] = set()
        self.peer_vectors: dict[str, dict[str, int]] = {}
        self.budgets = BudgetRequests()
        self._republish: set[str] = set()
        self.routes_used: dict[str, str] = {}
        self.next_try: dict[str, float] = {}
        self.fails: dict[str, int] = {}
        self.last_error: dict[str, str] = {}
        self.codes: dict[str, float] = {}
        # code -> the invitation it belongs to, and the latest invitation:
        # whoever made a code answers and cancels only its own requests.
        self.invites: dict[str, str] = {}
        self.invite = ''
        self.bad_tries: list[float] = []
        self.requests: dict[str, dict[str, Any]] = {}
        self.join: dict[str, Any] = {}
        self._tasks: list[asyncio.Task] = []
        self._dials: set[asyncio.Task] = set()
        # Bumped whenever this device leaves a group (or forgets a removed one):
        # a connection opened for the old group never attaches to the new one.
        self.generation = 0
        self._closing = False
        self._group_lock = asyncio.Lock()
        # Devices removed here this run: a handshake that started before the
        # removal never registers afterwards.
        self.removed_peers: set[str] = set()
        self._leaving = False
        self.group_removed = False
        self._preparing_group = False
        self._fresh_worker: asyncio.Task | None = None
        self._catchup_peers: set[str] = set()
        self._catchup_deadline = 0.0
        self._catchup_limit = 0.0
        # A replacement connection cannot deliver or cancel its predecessor's calls.
        self._calls: dict[tuple[wire.Channel, str], calls.PendingCall] = {}
        self._serving: dict[tuple[wire.Channel, str], calls.ServingCall] = {}
        self._leave_operation: tuple[str, asyncio.Task[list[str]]] | None = None
        # Devices that said they applied this device's departure (leave()).
        self._saw_leave: set[str] = set()
        self._exchanges: dict[wire.Channel, _ChannelExchange] = {}
        # One sender and at most one pending batch per connection. None means
        # read the backlog from the journal instead of buffering more entries.
        self._pushing: dict[wire.Channel, asyncio.Task] = {}
        self._pending_push: dict[wire.Channel, list[dict[str, Any]] | None] = {}
        self._runner = None
        self._udp = None
        self._wake = asyncio.Event()
        self._started = False
        # One process at a time syncs this install's devices (identity.RunLock).
        self._run_lock = ident.RunLock(self.home.folder() / 'running.lock')
        # ``cognitrix pair``: this process only pairs and syncs, then ends, so
        # it takes no work from the other devices (devices/cli.py).
        self.pairing_only = False
        # The app answers ``cognitrix pair`` run in a terminal here while it
        # runs (devices/control.py). Off for test services on their own database.
        self.serve_control = db_path is None
        self._control: Any = None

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

    def claim(self) -> bool:
        """Take this install's device sync for this process. False when
        another process (the app, or ``cognitrix pair``) has it."""
        return self._run_lock.acquire()

    def hold_scheduling(self) -> None:
        """Hold automatic runs until ``start`` has brought a saved group back.

        Only reads the local group file, so the app calls it before its
        scheduler's first look and leaves the slower start (the database, the
        listener, dialing the other devices) to the background. Without it the
        scheduler would see no service yet and run a grouped device's tasks as
        if it were on its own."""
        if self._started:
            return
        try:
            group = self.home.group()
        except Exception:  # noqa: BLE001 - start reads it again and reports
            logger.debug('Could not read the saved device group', exc_info=True)
            return
        self._preparing_group = bool(group)

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        claimed = self.claim()
        if not claimed:
            # Still started: the app must not lose sync to a stray command.
            logger.warning("Another Cognitrix process is syncing this install's devices; "
                           'two at once can miss changes until the next start.')
        await self._start_sync()
        # Only once the saved group is back (or being finished in the
        # background): a pair command can't race the start.
        if claimed and self.serve_control and not self.pairing_only:
            await self._start_control()

    async def _start_sync(self) -> None:
        try:
            self.db_path()
        except DeviceError as exc:
            self.unavailable = str(exc)
            # No sync here, so nothing to wait for (hold_scheduling).
            self._preparing_group = False
            return
        group = self.home.group()
        self._preparing_group = bool(group)
        if group.get('leave_announced'):
            await self._teardown()
        elif group.get('leaving'):
            # The process may have stopped before publishing its departure.
            # Give reachable peers a bounded opportunity to hear it first.
            self._leaving = True
            await self._enable(group)
            deadline = time.monotonic() + LEAVE_ACK_WAIT_S
            while self._catchup_peers and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            await self.leave(str(group['owner']))
        elif group.get('removed'):
            self.group_removed = True
            await self._pause_removed_tasks(group)
        elif group:
            if group.get('fresh_pending') and not await self._finish_fresh(group, resume=True):
                return
            await self._enable(self.home.group())

    def scheduling_ready(self) -> bool:
        """Start automatic runs after the first inbound catch-up, or the offline timeout."""
        return (not self._preparing_group and not self._leaving
                and (not self._catchup_peers or time.monotonic() >= self._catchup_deadline))

    async def _finish_fresh(self, group: dict[str, Any], *, resume: bool = False) -> bool:
        """Drain admitted runs before replacing the data their workers still use."""
        from cognitrix.devices import fresh_join

        owner = str(group['owner'])
        operation = str(group.get('fresh_operation') or f"{group['id']}:{group.get('joined_at', '')}")
        path = self.db_path()
        engine = Engine(path, self.home.identity().id, owner, self.keyring)
        await asyncio.to_thread(engine.setup)
        if await asyncio.to_thread(fresh_join.pause_starts, path, owner, operation):
            self._preparing_group = True
            if await asyncio.to_thread(fresh_join.busy, path, owner):
                self.join.update(state='finalizing', fresh=True, user=owner, waiting_for_runs=True)
                if resume:
                    # Serve the API while the person approves or cancels a run.
                    self._fresh_worker = asyncio.create_task(self._resume_fresh(group))
                    return False
                self._fresh_worker = asyncio.current_task()
                while await asyncio.to_thread(fresh_join.busy, path, owner):
                    await asyncio.sleep(0.5)
            await asyncio.to_thread(engine.drop_owned, operation)
            if self._db_path is None:
                # Provider keys live in a file, not in the rows just cleared:
                # the ones here wait for the group's instead of going out.
                from cognitrix.devices import provider_keys

                await asyncio.to_thread(provider_keys.hold_for_fresh_join)
        self.join.pop('waiting_for_runs', None)
        self.home.save_group({k: v for k, v in group.items() if k not in ('fresh_pending', 'fresh_operation')})
        return True

    async def _resume_fresh(self, group: dict[str, Any]) -> None:
        async with self._group_lock:
            await self._finish_fresh(group)
            await self._enable(self.home.group())
            self.join.update(state='joined', message='')

    async def stop(self) -> None:
        if self._fresh_worker is not None and not self._fresh_worker.done():
            worker = self._fresh_worker
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        if self._leave_operation:
            # Keep the channels available to finish a departure that was already requested.
            await asyncio.gather(asyncio.shield(self._leave_operation[1]), return_exceptions=True)
        self._closing = True
        self.generation += 1
        for request in self.requests.values():
            if not request['future'].done():
                request['future'].set_result(False)
        for task in [*self._dials, self.join.get('task')]:
            if task is not None and not task.done():
                task.cancel()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(BaseException):
                await task
        self._tasks.clear()
        from cognitrix.devices import blobs

        await blobs.cancel_mirror(self)
        for peer, channel in list(self.channels.items()):
            await self._close_channel(peer, channel)
        await self._stop_listener()
        if self._control is not None:
            control, self._control = self._control, None
            await control.stop()
        self._started = False
        self._run_lock.release()

    async def _start_control(self) -> None:
        from cognitrix.devices.control import ControlServer

        control = ControlServer(self)
        try:
            await control.start()
        except Exception:  # noqa: BLE001 - pairing from a terminal is extra; sync goes on without it
            logger.exception('`pair` from a terminal will not reach this app')
            return
        self._control = control

    def _settings(self) -> dict[str, Any]:
        return self.home.settings()

    def mirror_enabled(self) -> bool:
        saved = self._settings().get('mirror')
        if isinstance(saved, bool):
            return saved
        return device_role() == 'server'

    def mirror_budget_mb(self) -> int:
        from cognitrix.devices.blobs import DEFAULT_MIRROR_BUDGET_MB, MAX_MIRROR_BUDGET_MB, MIN_MIRROR_BUDGET_MB

        saved = self._settings().get('mirror_budget_mb')
        if isinstance(saved, int) and not isinstance(saved, bool):
            return max(MIN_MIRROR_BUDGET_MB, min(MAX_MIRROR_BUDGET_MB, saved))
        return DEFAULT_MIRROR_BUDGET_MB

    def is_peer_mirror(self, peer: str) -> bool:
        channel = self.channels.get(peer)
        if channel is not None and isinstance(channel.peer.get('mirror'), bool):
            return channel.peer['mirror']
        info = (self._settings().get('peers') or {}).get(peer) or {}
        if isinstance(info.get('mirror'), bool):
            return info['mirror']
        return False

    def _sync_hello_extra(self) -> dict[str, Any]:
        return {'mirror': self.mirror_enabled(), 'mirror_budget_mb': self.mirror_budget_mb()}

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
        self.group_removed = False
        self._preparing_group = True
        self.engine = Engine(self.db_path(), me.id, str(group.get('owner') or ''), self.keyring)
        # Saved sign-ins and provider keys travel sealed with the group key.
        await asyncio.to_thread(self.keyring.ensure, str(group.get('id') or ''))
        await asyncio.to_thread(self.engine.setup)
        await asyncio.to_thread(self.engine.resume_group, group['id'])
        await asyncio.to_thread(prepare_group, self.engine, group['id'])
        members = await asyncio.to_thread(self.engine.devices)
        if not group.get('leaving') and any(d['id'] == me.id and d.get('removed_at') for d in members):
            await self._removed()
            return
        starting = not any(t for t in self._tasks if not t.done())
        if starting:
            self._catchup_peers = {d['id'] for d in members if d['id'] != me.id and not d.get('removed_at')}
            self._catchup_deadline = time.monotonic() + SCHEDULER_CATCHUP_S
            self._catchup_limit = time.monotonic() + MAX_ACTIVE_CATCHUP_S
            self.next_try.clear()
        await self._drop_copies()
        self._closing = False
        from cognitrix.devices import provider_keys

        provider_keys.install()
        await self._start_listener()
        await self._publish_self()
        if self._db_path is None:
            from cognitrix.devices import chat_merge

            chat_merge.set_active(True)
        if starting:
            self._tasks = [asyncio.create_task(self._capture_loop()), asyncio.create_task(self._dial_loop()),
                           asyncio.create_task(self._repair_chats()),
                           asyncio.create_task(provider_keys.changed_here())]
        self._preparing_group = False

    def _traits(self) -> dict[str, str]:
        """This device's role and form, for its row in the devices list."""
        role = device_role()
        return {'role': role, 'form': device_form(role)}

    async def _publish_self(self) -> None:
        me = self.home.identity()
        values = {'name': me.name, 'public_key': me.public_key, 'platform': _platform.system() or '',
                  **self._traits(), 'version': _version(), 'addresses': self.my_addresses()}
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
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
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
        generation = self.generation
        members = {d['id']: d for d in await asyncio.to_thread(self.engine.devices)}
        try:
            channel = await wire.accept_sync(ws, self.home.identity(), group['id'], members,
                                             extra=self._sync_hello_extra())
        except (TimeoutError, wire.WireError) as exc:
            logger.info('Refused a sync connection: %s', exc)
            await ws.close()
            return ws
        await self._session(channel, initiator=False, group_id=group['id'], generation=generation)
        return ws

    def _current(self, group_id: str, generation: int) -> bool:
        """Still in the group a connection was opened and checked for."""
        group = self.home.group()
        return (not self._closing and self.engine is not None and generation == self.generation and bool(group)
                and not group.get('removed') and group.get('id') == group_id)

    # -- sync sessions -------------------------------------------------------------

    async def _session(self, channel: wire.Channel, initiator: bool, group_id: str, generation: int) -> None:
        peer = str(channel.peer.get('device'))
        me = self.home.identity().id
        if not self._current(group_id, generation):
            await channel.close()
            return
        rows = {d['id']: d for d in await asyncio.to_thread(self.engine.devices)}
        member = rows.get(peer)
        if (peer in self.removed_peers or not member or member.get('removed_at')
                or member.get('public_key') != channel.peer.get('pub') or not self._current(group_id, generation)
                or await asyncio.to_thread(self.keyring.barred, peer, str(member.get('added_at') or ''))):
            # Removed (or the group changed) while this handshake ran, or a
            # group key says it was taken out before the removal got here.
            await channel.close()
            return
        current = self.channels.get(peer)
        if current is not None:
            # One connection per pair: keep the one the lower device id opened.
            mine_wins = (me < peer) == initiator
            if not mine_wins:
                await channel.close()
                return
        self.channels[peer] = channel
        self._exchanges[channel] = _ChannelExchange()
        self.peer_vectors.pop(peer, None)
        self.fails[peer] = 0
        self.last_error.pop(peer, None)
        self._remember(peer, synced=False)
        if getattr(channel, 'supports_calls', False):
            from cognitrix.devices import blobs, computer

            computer.on_connect(self, peer)  # it may lend itself as a computer
            blobs.schedule_mirror(self)
        try:
            if current is not None:
                await self._close_channel(peer, current)
            # Every group key first, so whatever comes next opens there.
            await channel.send({'t': 'keys', 'keys': await self._keys_for(peer)})
            await channel.send({'t': 'have', 'v': await asyncio.to_thread(self.engine.vector),
                                'needs': await asyncio.to_thread(self.engine.needs)})
            while True:
                msg = await channel.recv()
                if msg is None or self.channels.get(peer) is not channel or not self._current(group_id, generation):
                    break
                await self._handle(peer, channel, msg)
        except (wire.WireError, ConnectionError, asyncio.CancelledError, RuntimeError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.info('Sync with %s ended: %s', peer, exc)
        finally:
            was_current = self.channels.get(peer) is channel
            await self._close_channel(peer, channel)
            if was_current and self._current(group_id, generation):
                self._remember(peer, synced=False)
            replacement = self.channels.get(peer)
            if replacement is not None and replacement is not channel and self._current(group_id, generation):
                # Two devices that dialed each other at once keep one
                # connection; changes pushed over the one that closed may not
                # have landed, so both sides ask again over the one kept.
                with contextlib.suppress(Exception):
                    await replacement.send({'t': 'have', 'v': await asyncio.to_thread(self.engine.vector),
                                            'needs': await asyncio.to_thread(self.engine.needs)})

    async def _handle(self, peer: str, channel: wire.Channel, msg: dict[str, Any]) -> None:
        kind = msg.get('t')
        exchange = self._exchanges.get(channel)
        if kind == 'have':
            vector = _vector(msg.get('v'))
            if exchange:
                exchange.vector = vector
                exchange.greeted.clear()
            if self.channels.get(peer) is channel:
                self.peer_vectors[peer] = vector
            if vector:
                await asyncio.to_thread(self.engine.record_peer_vector, peer, vector)
            # Everything this device has up to here goes out below; entries
            # newer than this go out live. The other side may then count
            # itself caught up to this point, gaps included (they were
            # replaced by later entries), and no further.
            # Include local writes that the periodic capture has yet to log.
            # The peer releases its scheduler on our caught_up reply.
            async with self.lock:
                pending = await asyncio.to_thread(self.engine.capture, None)
                upto = await asyncio.to_thread(self.engine.vector)
            if pending:
                await self._push(pending)
            await self._send_missing(peer, channel, vector)
            await self._send_full(channel, msg.get('needs'))
            # During Leave only the ordered replay below may advance the
            # peer's vector. An ordinary greeting still receives its reply.
            await channel.send({'t': 'caught_up', 'v': {} if self._leaving else upto})
            if exchange:
                exchange.greeted.set()
        elif kind == 'entries':
            items = msg.get('items') if isinstance(msg.get('items'), list) else []
            async with self.lock:
                if self.group_removed:
                    return
                fresh, needs = await asyncio.to_thread(self.engine.apply, items)
            if items and peer in self._catchup_peers:
                # A reachable peer may be streaming a large backlog. Give it
                # time while progress continues, with an absolute upper bound.
                self._catchup_deadline = min(self._catchup_limit, time.monotonic() + SCHEDULER_CATCHUP_S)
            if needs:
                await channel.send({'t': 'need', 'items': [list(n) for n in needs]})
            # Synced chats open to their owner here before the sender hears
            # they arrived (and a missed one is repaired at the next start).
            await self._claim_chats(fresh)
            ack: dict[str, Any] = {'t': 'ack', 'v': await asyncio.to_thread(self.engine.vector)}
            if any(isinstance(i, dict) and i.get('t') == DEVICES_TABLE and i.get('r') == peer for i in items) \
                    and await self._gone(peer):
                # A receipt for the sender's departure itself: the vector
                # above can stop short of it (a gap the sender's log no
                # longer holds), and this connection closes next.
                ack['left'] = True
            await channel.send(ack)
            self._remember(peer, synced=True)
            if fresh:
                await self._push(fresh)
                await self._after_apply(fresh)
        elif kind in ('budget_request', 'budget_reply', 'budget_retire'):
            await self.budgets.handle(self, peer, channel, msg)
        elif kind == 'need':
            await self._send_full(channel, msg.get('items'))
        elif kind == 'caught_up':
            peer_upto = _vector(msg.get('v'))
            if peer_upto:
                await asyncio.to_thread(self.engine.record_peer_vector, peer, peer_upto)
            async with self.lock:
                if self.group_removed:
                    return
                # Applying first collects this device's own pending changes:
                # they go out like any other.
                fresh, _ = await asyncio.to_thread(self.engine.apply, [], peer_upto)
            self._catchup_peers.discard(peer)
            self._remember(peer, synced=True)
            if fresh:
                await self._push(fresh)
                await self._after_apply(fresh)
        elif kind == 'call':
            if not channel.supports_calls:
                await channel.send({'t': 'reply', 'id': msg.get('id'), 'ok': False, 'code': 'unknown',
                                    'm': 'Update this device to make calls.'})
                return
            key = (channel, str(msg.get('id') or ''))
            if key[1] and key not in self._serving:
                credits = asyncio.BoundedSemaphore(calls.EVENT_WINDOW)
                task = asyncio.create_task(self._serve(peer, channel, msg, credits))
                self._serving[key] = calls.ServingCall(task, credits)
                task.add_done_callback(lambda _t, k=key: self._serving.pop(k, None))
        elif kind in ('event', 'reply'):
            waiting = self._calls.get((channel, str(msg.get('id') or '')))
            if waiting is not None and not waiting.disconnected and not waiting.replied:
                if kind == 'event' and waiting.messages.qsize() >= calls.EVENT_WINDOW:
                    raise wire.WireError('protocol', 'Too many unacknowledged call events.')
                waiting.messages.put_nowait(msg)
                if kind == 'reply':
                    waiting.replied = True
        elif kind in ('cancel', 'event_ack'):
            serving = self._serving.get((channel, str(msg.get('id') or '')))
            if serving is not None:
                if kind == 'cancel':
                    serving.task.cancel()
                else:
                    try:
                        serving.credits.release()
                    except ValueError:
                        raise wire.WireError('protocol', 'Unexpected event acknowledgement.') from None
        elif kind == 'ack':
            vector = _vector(msg.get('v'))
            if self.channels.get(peer) is channel:
                self.peer_vectors[peer] = vector
            if vector:
                await asyncio.to_thread(self.engine.record_peer_vector, peer, vector)
            if exchange:
                exchange.vector = vector
                if exchange.pending:
                    exchange.pending -= 1
                    if not exchange.pending:
                        exchange.delivered.set()
                if exchange.departure:
                    origin, seq = exchange.departure
                    if msg.get('left') is True or vector.get(origin, 0) >= seq:
                        self._saw_leave.add(peer)
            self._remember(peer, synced=True)
        elif kind == 'keys':
            if await asyncio.to_thread(self.keyring.learn, msg.get('keys')):
                # A new key may say a device was taken out before its removal
                # reaches this one: stop syncing with it from now.
                await self._drop_barred()
                await self._share_keys(but=peer)
                # Values that couldn't be opened before: ask for them again.
                needs = await asyncio.to_thread(self.engine.needs)
                if needs:
                    await channel.send({'t': 'need', 'items': [list(n) for n in needs]})
        elif kind == 'peer_meta':
            from cognitrix.devices import blobs

            if isinstance(msg.get('mirror'), bool):
                channel.peer['mirror'] = msg['mirror']
            budget = msg.get('mirror_budget_mb')
            if isinstance(budget, int) and not isinstance(budget, bool) \
                    and blobs.MIN_MIRROR_BUDGET_MB <= budget <= blobs.MAX_MIRROR_BUDGET_MB:
                channel.peer['mirror_budget_mb'] = budget
            self._remember(peer, synced=False)

    async def _share_keys(self, but: str | None = None) -> None:
        """Tell the connected devices every group key they may have, before
        anything sealed with a new one goes to them."""
        for peer, channel in list(self.channels.items()):
            if peer != but:
                with contextlib.suppress(Exception):
                    await channel.send({'t': 'keys', 'keys': await self._keys_for(peer)})

    async def _keys_for(self, peer: str) -> list[dict[str, Any]]:
        """The group keys that may go to ``peer``: none to a removed device,
        and never one made when it was taken out."""
        row = next((d for d in await asyncio.to_thread(self.engine.devices) if d['id'] == peer), None) \
            if self.engine is not None else None
        if row is None or row.get('removed_at') or peer in self.removed_peers:
            return []
        return await asyncio.to_thread(self.keyring.keys_for, peer, str(row.get('added_at') or ''))

    async def _drop_barred(self) -> None:
        if self.engine is None:
            return
        rows = {d['id']: d for d in await asyncio.to_thread(self.engine.devices)}
        for peer in list(self.channels):
            added = str((rows.get(peer) or {}).get('added_at') or '')
            if await asyncio.to_thread(self.keyring.barred, peer, added):
                self.removed_peers.add(peer)
                channel = self.channels.get(peer)
                if channel is not None:
                    await self._close_channel(peer, channel)

    # -- calls to other devices ------------------------------------------------

    def online(self, device_id: str) -> bool:
        return device_id in self.channels

    def device_name(self, device_id: str) -> str:
        """A device's name, as the group lists it (its id if unknown)."""
        if self.engine is None:
            return device_id
        for row in self.engine.devices():
            if row['id'] == device_id:
                return str(row.get('name') or device_id)
        return device_id

    async def call(self, device_id: str, op: str, args: dict[str, Any] | None = None, *,
                   on_event=None, timeout: float | None = 30.0, sync_first: bool = False) -> Any:
        """Run a registered operation on the selected connection. With
        sync_first, pending local writes reach that connection's peer first."""
        channel = self.channels.get(device_id)
        if channel is None or self.engine is None:
            raise calls.CallError('offline', f'{self.device_name(device_id)} is offline.')
        if not channel.supports_calls:
            raise calls.CallError('unknown', f'{self.device_name(device_id)} needs an update to receive calls.')

        if sync_first:
            try:
                await self._sync_before_call(device_id, channel, args or {})
            except Exception as exc:  # includes database as well as transport failures
                logger.warning('Could not sync before call to %s: %s', device_id, exc)
                raise calls.CallError('sync', f'Could not finish syncing with {self.device_name(device_id)}. '
                                      'The request was not sent.') from exc
        return await self._call_on_channel(device_id, channel, op, args or {}, on_event, timeout)

    async def _sync_before_call(self, peer: str, channel: wire.Channel, args: dict[str, Any]) -> None:
        async with asyncio.timeout(CALL_SYNC_TIMEOUT_S):
            await self._sync_snapshot(peer, channel, args)

    async def _sync_snapshot(self, peer: str, channel: wire.Channel, args: dict[str, Any]) -> None:
        # Capture all dirty rows as one snapshot. Other peers catch up from
        # the durable log in the regular capture loop; their links cannot
        # hold up this device's turn or make each pending call buffer a copy.
        async with self.lock:
            self._republish.update(self.channels)
            fresh = await asyncio.to_thread(self.engine.capture, 0)
        if any(entry['t'] == DEVICES_TABLE for entry in fresh):
            self._wake.set()
        # Ask this connection what actually arrived. A previous capture may have
        # committed but still be sending, or the device may just have reconnected.
        state = await self._call_on_channel(peer, channel, '_sync_state', {}, None, 30)
        upto = await asyncio.to_thread(self.engine.vector)
        await self._send_missing(peer, channel, _vector(state['v']))
        await channel.send({'t': 'caught_up', 'v': upto})
        await self._send_full(channel, state['needs'])
        # The serial receiver applies all preceding entries before this reply.
        # In particular, an append can discover a missing base and request repair.
        state = await self._call_on_channel(peer, channel, '_sync_state', {}, None, 30)
        if state['needs']:
            await self._send_full(channel, state['needs'])
            state = await self._call_on_channel(peer, channel, '_sync_state', {}, None, 30)
            relevant = {('sessions', args.get('session_id')), ('agents', args.get('agent_id'))}
            if any((table, row) in relevant for table, row, _ in state['needs']):
                raise calls.CallError('sync', 'The chat or its agent is still waiting for changes.')

    async def _call_on_channel(self, peer: str, channel: wire.Channel, op: str, args: dict[str, Any],
                               on_event, timeout: float | None) -> Any:
        if self.channels.get(peer) is not channel:
            raise calls.CallError('offline', f'{self.device_name(peer)} disconnected before the request was sent.')
        call_id = secrets.token_hex(8)
        key = (channel, call_id)
        pending = calls.PendingCall()
        self._calls[key] = pending
        finished = False

        def interrupted() -> calls.CallError:
            return calls.CallError('interrupted', f'Lost contact with {self.device_name(peer)}. '
                                   'Work may already have run. Check the chat there before retrying.')

        try:
            try:
                async with asyncio.timeout(timeout):
                    await channel.send({'t': 'call', 'id': call_id, 'op': op, 'a': args})
            except (ConnectionError, RuntimeError, TimeoutError) as exc:
                raise interrupted() from exc
            while True:
                try:
                    msg = await asyncio.wait_for(pending.messages.get(), timeout)
                except TimeoutError:
                    raise calls.CallError('timeout', f'{self.device_name(peer)} did not answer in time. '
                                          'Check the result there before retrying.') from None
                if msg is None or (pending.disconnected and not pending.replied):
                    raise interrupted()
                if msg.get('t') == 'event':
                    if on_event is not None:
                        pending.delivering = asyncio.ensure_future(on_event(msg.get('e')))
                        try:
                            await pending.delivering
                        except asyncio.CancelledError:
                            if pending.disconnected and not asyncio.current_task().cancelling():
                                raise interrupted() from None
                            raise
                        finally:
                            pending.delivering = None
                    if not pending.replied:
                        # Acknowledging after delivery backpressures this one call.
                        try:
                            await channel.send({'t': 'event_ack', 'id': call_id})
                        except (ConnectionError, RuntimeError) as exc:
                            if not pending.replied:
                                raise interrupted() from exc
                    continue
                finished = True
                if msg.get('ok'):
                    return msg.get('r')
                raise calls.CallError(str(msg.get('code') or 'failed'), str(msg.get('m') or 'The call failed.'))
        finally:
            self._calls.pop(key, None)
            if not finished and not pending.disconnected and self.channels.get(peer) is channel:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(2):
                        await channel.send({'t': 'cancel', 'id': call_id})

    def _drop_calls(self, channel: wire.Channel) -> None:
        for (owner, _), pending in list(self._calls.items()):
            if owner is channel and not pending.disconnected:
                pending.disconnected = True
                if not pending.replied:
                    if pending.delivering is not None:
                        pending.delivering.cancel()
                    pending.messages.put_nowait(None)
        for (owner, _), serving in list(self._serving.items()):
            if owner is channel:
                serving.task.cancel()

    async def _serve(self, peer: str, channel: wire.Channel, msg: dict[str, Any],
                     credits: asyncio.BoundedSemaphore) -> None:
        call_id = str(msg.get('id'))
        name = str(msg.get('op') or '')
        args = msg.get('a') if isinstance(msg.get('a'), dict) else {}

        async def send_event(event: dict[str, Any], *, compress: bool = True) -> None:
            await credits.acquire()
            await channel.send({'t': 'event', 'id': call_id, 'e': event}, compress=compress)

        try:
            if name == '_sync_state':
                result = {'v': await asyncio.to_thread(self.engine.vector),
                          'needs': await asyncio.to_thread(self.engine.needs)}
            else:
                calls.load()
                handler = calls.OPS.get(name)
                if handler is None:
                    raise calls.CallError('unknown', "This device doesn't know that request; it may need an update.")
                if self.pairing_only:
                    # ``cognitrix pair`` ends in a moment: work started in it would be cut off.
                    raise calls.CallError('offline', f'{self.home.identity().name} is only pairing from a terminal '
                                          'right now. Start Cognitrix there to work on it.')
                token = calls.serving_device.set(self)
                try:
                    result = await handler(peer, args, send_event)
                finally:
                    calls.serving_device.reset(token)
            if name in calls.TURN_OPS and isinstance(result, dict):
                # Another message may be sent as soon as this reply arrives.
                # Deliver the executor's saved history before its terminal event.
                try:
                    await self._sync_before_call(peer, channel, args)
                except Exception as exc:  # the completed result still goes back
                    logger.warning('Could not finish syncing call %s to %s: %s', call_id, peer, exc)
                    # Execution has a known outcome even if its history still
                    # needs the next sync. Subsequent turns check the revision.
                    result = {**result, 'sync_pending': True}
            reply = {'t': 'reply', 'id': call_id, 'ok': True, 'r': result}
        except asyncio.CancelledError:
            return
        except calls.CallError as exc:
            reply = {'t': 'reply', 'id': call_id, 'ok': False, 'code': exc.code, 'm': exc.message}
        except Exception as exc:  # noqa: BLE001 - told to the caller
            logger.exception('A call from %s (%s) failed', peer, name)
            reply = {'t': 'reply', 'id': call_id, 'ok': False, 'code': 'failed', 'm': str(exc) or 'It failed.'}
        with contextlib.suppress(Exception):
            await channel.send(reply)

    async def _gone(self, device_id: str) -> bool:
        rows = await asyncio.to_thread(self.engine.devices)
        return any(d['id'] == device_id and d.get('removed_at') for d in rows)

    async def _send_entries(self, channel: wire.Channel, items: list[dict[str, Any]]) -> None:
        # All supported peers acknowledge each entries frame, including an
        # empty one, after any requests for whole values made by that frame.
        exchange = self._exchanges.get(channel)
        if exchange:
            exchange.pending += 1
            exchange.delivered.clear()
        await channel.send({'t': 'entries', 'items': items})

    async def _send_missing(self, peer: str, channel: wire.Channel, vector: dict[str, int],
                            hold: tuple[str, int] | None = None) -> None:
        """Send ``peer`` every entry it lacks, but ``hold`` (origin, seq)."""
        sent = dict(vector)
        while True:
            items = await asyncio.to_thread(self.engine.entries_after, sent, BATCH, peer)
            if not items or (self._leaving and hold is None):
                return
            out = [i for i in items if (i['o'], i['s']) != hold]
            if out:
                await self._send_entries(channel, out)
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
            await self._send_entries(channel, out)

    async def _push(self, entries: list[dict[str, Any]]) -> None:
        """Send live changes to every connected device. Each device's sends
        run on their own, in order: a slow device holds up neither the others
        nor the connection loop that called this (which must keep reading)."""
        if self._leaving:
            return
        for peer, channel in self.channels.items():
            items = [e for e in entries if e['o'] != peer]
            if not items:
                continue
            pending = self._pending_push.setdefault(channel, [])
            if pending is not None:
                if len(pending) + len(items) <= BATCH:
                    pending.extend(items)
                else:
                    self._pending_push[channel] = None
            if channel not in self._pushing:
                self._pushing[channel] = asyncio.create_task(self._push_to(peer, channel))

    async def _push_to(self, peer: str, channel: wire.Channel) -> None:
        try:
            while not self._leaving and channel in self._pending_push:
                items = self._pending_push.pop(channel)
                if items is None:
                    # Start at the acknowledged vector: relays can deliver an
                    # older entry after a newer one from the same origin.
                    await self._send_missing(peer, channel, self.peer_vectors.get(peer, {}))
                else:
                    await self._send_entries(channel, items)
        except Exception as exc:  # noqa: BLE001 - a new session catches up from its journal
            logger.info('Could not send changes to %s: %s', peer, exc)
            await channel.close()
        finally:
            self._pushing.pop(channel, None)
            self._pending_push.pop(channel, None)

    async def _finish_live_send(self, channel: wire.Channel) -> None:
        task = self._pushing.get(channel)
        if task is not None:
            await asyncio.shield(task)

    async def _close_channel(self, peer: str, channel: wire.Channel) -> None:
        if self.channels.get(peer) is channel:
            del self.channels[peer]
            from cognitrix.devices import computer

            computer.disconnected(peer)
        self._pending_push.pop(channel, None)
        sender = self._pushing.get(channel)
        if sender is not None:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            # A sender cancelled before it starts does not run its finally.
            self._pushing.pop(channel, None)
        await self._stop_leave_exchange(channel)
        self._drop_calls(channel)
        await channel.close()

    async def _claim_chats(self, entries: list[dict[str, Any]] | None) -> None:
        """Synced chats get this install's ownership record (and lose it when
        deleted elsewhere). ``None``: every chat of the owner's, to repair."""
        if self.engine is None or self._db_path is not None:
            return
        ids = None if entries is None else {e['r'] for e in entries if e['t'] == 'sessions'}
        if ids is not None and not ids:
            return
        try:
            from cognitrix.devices.chats import reconcile_chats

            await reconcile_chats(self.engine.owner, ids, self.engine)
        except Exception:  # noqa: BLE001
            logger.exception('Could not open synced chats to their owner here')

    async def _repair_chats(self) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(2)
            await self._claim_chats(None)

    async def _drop_copies(self) -> None:
        """Files kept here for rows another device deleted or made again."""
        dropped = self.engine.take_dropped() if self.engine is not None else []
        if not dropped:
            return
        from cognitrix.devices import files

        try:
            await files.drop_copies(dropped)
        except Exception:  # noqa: BLE001 - left for the next delete or the quota
            logger.exception('Could not remove local copies of synced files')

    async def _after_apply(self, entries: list[dict[str, Any]]) -> None:
        await self._drop_copies()
        tables = {e['t'] for e in entries}
        if DEVICES_TABLE in tables:
            await self._check_still_member()
            for row in await asyncio.to_thread(self.engine.devices):
                if row.get('removed_at') and row['id'] in self.channels:
                    await self._close_channel(row['id'], self.channels[row['id']])
        try:
            from cognitrix.devices import blobs, hooks

            await hooks.changed(tables, entries)
            blobs.schedule_mirror(self)
        except Exception:  # noqa: BLE001
            logger.exception('Could not refresh after synced changes')

    async def _removal_stands(self, removed_at: Any) -> bool:
        me = self.home.identity().id
        mine = next((d for d in await asyncio.to_thread(self.engine.devices) if d['id'] == me), None)
        added = str((mine or {}).get('added_at') or '')
        return not added or str(removed_at or '') >= added

    async def _check_still_member(self) -> None:
        if self._leaving:
            return  # this device's own departure: leave() finishes it
        me = self.home.identity().id
        for row in await asyncio.to_thread(self.engine.devices):
            if row['id'] == me and row.get('removed_at'):
                await self._removed()

    async def _removed(self) -> None:
        group = self.home.group()
        if group and not group.get('removed'):
            self.group_removed = True
            self._preparing_group = True
            group['removed'] = int(time.time())
            self.home.save_group(group)
            logger.warning('This device was removed from its device group; it no longer syncs.')
        for peer, channel in list(self.channels.items()):
            await self._close_channel(peer, channel)
        if group:
            await self._pause_removed_tasks(group)

    async def _pause_removed_tasks(self, group: dict[str, Any]) -> None:
        # A restart after persisting the removal but before pausing finishes
        # this step. Later restarts retain anything the user explicitly re-arms.
        if not group.get('tasks_paused'):
            self._preparing_group = True
            engine = self.engine or Engine(self.db_path(), self.home.identity().id, str(group['owner']))
            async with self.lock:
                current = self.home.group()
                if current.get('id') != group.get('id') or not current.get('removed'):
                    return
                if not current.get('tasks_paused'):
                    await asyncio.to_thread(engine.pause_departed_tasks, group['id'])
                    self.home.save_group({**current, 'tasks_paused': True})
        self._catchup_peers.clear()
        self._preparing_group = False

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
        channel = self.channels.get(peer)
        if channel is not None:
            from cognitrix.devices import blobs

            if isinstance(channel.peer.get('mirror'), bool):
                info['mirror'] = channel.peer['mirror']
            budget = channel.peer.get('mirror_budget_mb')
            if isinstance(budget, int) and not isinstance(budget, bool) \
                    and blobs.MIN_MIRROR_BUDGET_MB <= budget <= blobs.MAX_MIRROR_BUDGET_MB:
                info['mirror_budget_mb'] = budget
        self.home.save_settings(settings)

    async def _capture_loop(self) -> None:
        from cognitrix.devices import provider_keys

        last_compact = time.monotonic()
        while True:
            if self._db_path is None:
                # `cognitrix keys` writes the key file while the app runs.
                with contextlib.suppress(Exception):
                    await provider_keys.check_file()
            try:
                compact_engine = None
                async with self.lock:
                    if self.group_removed:
                        return
                    entries = await asyncio.to_thread(self.engine.capture)
                    if not entries and time.monotonic() - last_compact >= COMPACT_EVERY_S:
                        last_compact = time.monotonic()
                        compact_engine = self.engine
                if compact_engine is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(compact_engine.compact)
                republish, self._republish = self._republish, set()
                if entries:
                    await self._push(entries)
                    if any(e['t'] == DEVICES_TABLE for e in entries):
                        self._wake.set()
                for peer in republish:
                    channel = self.channels.get(peer)
                    if channel is not None:
                        try:
                            await self._send_missing(peer, channel, self.peer_vectors.get(peer, {}))
                        except (ConnectionError, RuntimeError):
                            pass  # a reconnect catches up from the log
                if entries:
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
            task = asyncio.create_task(self._dial(row, group, self.generation))
            self._dials.add(task)
            task.add_done_callback(self._dials.discard)

    def _addresses_for(self, row: dict[str, Any]) -> list[str]:
        learned = (self._settings().get('routes') or {}).get(row['id']) or []
        used = self.routes_used.get(row['id'])
        out = routes.ordered(list(row.get('addresses') or []) + list(learned))
        if used in out:
            out.remove(used)
            out.insert(0, used)
        return out

    async def _dial(self, row: dict[str, Any], group: dict[str, Any], generation: int) -> None:
        import aiohttp

        peer = row['id']
        self.next_try[peer] = time.time() + 3600  # one attempt at a time
        error = 'No address to reach it at yet.'
        for address in self._addresses_for(row):
            if peer in self.channels:
                return
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S))
            try:
                ws = await session.ws_connect(routes.url(address, '/sync'), heartbeat=30, **routes.dial_options(address),
                                              max_msg_size=wire.MAX_MESSAGE, autoping=True)
                channel = await wire.dial_sync(ws, self.home.identity(), group['id'], row,
                                               extra=self._sync_hello_extra())
            except wire.WireError as exc:
                await session.close()
                if exc.code == 'removed' and self._current(group['id'], generation) \
                        and await self._removal_stands(exc.detail):
                    # Signed by a member over this group's handshake
                    # (wire.dial_sync), and not older than this device's
                    # latest admission.
                    await self._removed()
                    return
                error = str(exc)
                continue
            except Exception as exc:  # noqa: BLE001 - try the next address
                await session.close()
                error = f"Couldn't reach {address} ({type(exc).__name__})."
                continue
            if not self._current(group['id'], generation):
                await channel.close()
                await session.close()
                return
            self.routes_used[peer] = address
            try:
                await self._session(channel, initiator=True, group_id=group['id'], generation=generation)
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
        from cognitrix.computer.paired import new_code

        self.db_path()  # before any group exists: an unsupported database makes none
        async with self._group_lock:
            self._check_owner(user_id)
            if self.join.get('state') in ('connecting', 'waiting', 'finalizing'):
                raise DeviceError('This device is joining another device. Cancel that first.', 409)
            group = self.home.group()
            if not group or group.get('removed'):
                if group and group.get('removed'):
                    await self._forget_group()
                group = self.home.new_group(str(user_id))
                await self._enable(group)
                await asyncio.to_thread(self.engine.snapshot)
            else:
                await self._enable(group)
            if self._runner is None:
                raise DeviceError(self.listen_error or "Other devices can't reach this one.", 409)
            code = new_code()
            # One open code at a time; a group change clears it.
            self.codes = {code: time.time() + CODE_TTL_S}
            self.invite = secrets.token_hex(8)
            self.invites = {code: self.invite}
        return {'code': code, 'expires_in': CODE_TTL_S, 'addresses': self.my_addresses(), 'port': self.port,
                'name': self.home.identity().name, 'invite': self.invite}

    async def cancel_codes(self, invite: str | None = None) -> None:
        """Stop showing the code. A group that never got a second device is
        let go too, so this device can join another one instead. With
        ``invite``, only while that is still the latest invitation: a code made
        since (in Settings or another terminal) stays."""
        async with self._group_lock:
            if invite is not None and invite != self.invite:
                return
            self.codes.clear()
            self.invites.clear()
            self.invite = ''
            if await self._solo_group():
                await self._forget_group()

    async def _solo_group(self) -> bool:
        """In a group no other device ever joined."""
        group = self.home.group()
        if not group or group.get('removed') or self.engine is None or self.requests:
            return False
        me = self.home.identity().id
        return not any(d['id'] != me for d in await asyncio.to_thread(self.engine.devices))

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
            logger.info('A pairing attempt failed: %r', exc)
            if isinstance(exc, wire.WireError) and exc.code == 'code':
                self.bad_tries.append(now)
                if len(self.bad_tries) >= BAD_TRIES:
                    self.codes.clear()  # too many wrong codes: make a new one
            await ws.close()
            return ws
        if used not in self._open_codes():
            # Used, canceled or run out while this handshake ran: one code,
            # one request.
            with contextlib.suppress(Exception):
                await pairing.channel.send({'t': 'denied'})
            await pairing.channel.close()
            return ws
        self.codes.pop(used, None)
        invite = self.invites.pop(used, '')
        group_at_start = (self.home.group() or {}).get('id')
        generation = self.generation
        request_id = secrets.token_hex(8)
        decided: asyncio.Future = asyncio.get_running_loop().create_future()
        peer = pairing.peer
        self.requests[request_id] = {
            'id': request_id, 'device': peer.get('device'), 'name': str(peer.get('name') or '')[:60],
            'platform': str(peer.get('platform') or '')[:40], 'version': str(peer.get('version') or '')[:40],
            'check': pairing.check, 'at': int(now), 'future': decided, 'invite': invite,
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
            async with self._group_lock:
                await self._admit(pairing, peer, str(group_at_start), generation)
        finally:
            await pairing.channel.close()
        return ws

    async def _admit(self, pairing: wire.Pairing, peer: dict[str, Any], group_id: str, generation: int) -> None:
        """Add an allowed device to the group the request came in for. Runs
        under the group lock, so the group can't change underneath."""
        if not self._current(group_id, generation):
            await pairing.channel.send({'t': 'denied'})
            return
        self.removed_peers.discard(str(peer['device']))
        addresses = [routes.clean(a) for a in peer.get('addresses') or [] if isinstance(a, str)][:8]
        await asyncio.to_thread(
            self.engine.put_device, peer['device'], name=str(peer.get('name') or '')[:60],
            public_key=peer['pub'], platform=str(peer.get('platform') or '')[:40],
            role=_clean(peer.get('role'), ROLES), form=_clean(peer.get('form'), FORMS),
            version=str(peer.get('version') or '')[:40], addresses=[a for a in addresses if a],
            added_at=_now(), added_by=self.home.identity().id, removed_at=None, removed_by=None)
        async with self.lock:
            captured = await asyncio.to_thread(self.engine.capture)
        if captured:
            await self._push(captured)  # the devices already here hear of the new one too
        if not self._current(group_id, generation):
            await pairing.channel.send({'t': 'denied'})
            return
        await pairing.channel.send({'t': 'welcome', 'group': group_id,
                                    'devices': await asyncio.to_thread(self.engine.devices),
                                    'keys': await self._keys_for(str(peer['device']))})
        with contextlib.suppress(Exception):
            await asyncio.wait_for(pairing.channel.recv(), 30)
        self._wake.set()

    def pending_requests(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in r.items() if k != 'future'} for r in self.requests.values()]

    def decide(self, request_id: str, allow: bool, invite: str | None = None) -> None:
        req = self.requests.get(request_id)
        if not req:
            raise DeviceError('That request is gone. Ask the other device to try again.', 404)
        if invite is not None and req.get('invite') != invite:
            # Never allow a device that used another code than the one shown.
            raise DeviceError('That request came with another pairing code.', 409)
        if not req['future'].done():
            req['future'].set_result(bool(allow))

    # -- pairing: this device joins with a code --------------------------------------

    async def start_join(self, user_id: str, address: str, code: str, fresh: bool = False) -> dict[str, Any]:
        from cognitrix.computer.paired import normalize_code

        address = routes.clean(address)
        code = normalize_code(code)
        if not address:
            raise DeviceError("That address doesn't look right. Use the one the other device shows.")
        if not code:
            raise DeviceError('The code has 8 letters and numbers, like ABCD-2345.')
        self.db_path()
        async with self._group_lock:
            self._check_owner(user_id)
            if self.join.get('state') in ('connecting', 'waiting', 'finalizing'):
                raise DeviceError('A pairing is already under way.', 409)
            if fresh:
                from cognitrix.devices import fresh_join

                if await asyncio.to_thread(fresh_join.busy, self.db_path(), str(user_id)):
                    raise DeviceError('Finish or cancel active task runs before starting fresh.', 409)
            group = self.home.group()
            if group and not group.get('removed'):
                if not await self._solo_group():
                    raise DeviceError('This device is already in a device group. Leave it first.', 409)
                # Only this device in it (a code shown, nobody joined): let it go.
                self.codes.clear()
                await self._forget_group()
            self.join = {'state': 'connecting', 'id': secrets.token_hex(8), 'address': address, 'at': int(time.time()),
                         'user': str(user_id), 'fresh': bool(fresh)}
        task = asyncio.create_task(self._join(user_id, address, code, fresh))
        self.join['task'] = task
        return self.join_status()

    def join_status(self, user_id: str | None = None) -> dict[str, Any]:
        """The join under way, for the person who started it only."""
        if user_id is not None and self.join.get('user') != str(user_id):
            return {}
        return {k: v for k, v in self.join.items() if k not in ('task', 'user')}

    def cancel_join(self, user_id: str | None = None, join_id: str | None = None) -> None:
        if join_id is not None and self.join.get('id') != join_id:
            return  # that join is over; another may be under way
        if user_id is not None and self.join and self.join.get('user') != str(user_id):
            raise DeviceError('Another person on this device started that pairing.', 403)
        if self.join.get('state') == 'finalizing':
            raise DeviceError('The other device already allowed this one; joining is finishing.', 409)
        task = self.join.get('task')
        if task and not task.done():
            task.cancel()
        self.join = {}

    async def _join(self, user_id: str, address: str, code: str, fresh: bool) -> None:
        import aiohttp

        me = self.home.identity()
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S))
        try:
            ws = await session.ws_connect(routes.url(address, '/pair'), heartbeat=30, max_msg_size=wire.MAX_MESSAGE,
                                          **routes.dial_options(address))
            pairing = await wire.dial_pair(ws, me, code, {
                'platform': _platform.system() or '', **self._traits(), 'version': _version(),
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
            # Allowed: from here the join finishes even if canceled, so this
            # device never ends up with its data replaced and no group.
            self.join.update(state='finalizing')
            finish = asyncio.ensure_future(self._finish_join(user_id, address, fresh, answer, devices,
                                                            inviter, pairing))
            await asyncio.shield(finish)
        except asyncio.CancelledError:
            if self.join.get('state') != 'finalizing':
                self.join.update(state='canceled')
            raise
        except DeviceError as exc:
            self.join.update(state='failed', message=str(exc))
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

    async def _finish_join(self, *args: Any) -> None:
        try:
            async with self._group_lock:
                await self._accept_welcome(*args)
        except DeviceError as exc:
            self.join.update(state='failed', message=str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception('Joining the device group failed')
            self.join.update(state='failed', message=f'Joining failed: {exc}')

    async def _accept_welcome(self, user_id: str, address: str, fresh: bool, answer: dict[str, Any],
                              devices: list, inviter: str, pairing: wire.Pairing) -> None:
        """The other device allowed this one (and proved it knew the code):
        join its group. Runs under the group lock, so a code shown here in the
        meantime can't be swept away."""
        me = self.home.identity()
        group = self.home.group()
        if group and not group.get('removed'):
            raise DeviceError('This device started its own device group while waiting. Leave it, then '
                              'join again.', 409)
        if group or self.engine is not None:
            # A removed device joining a group: nothing of the old group's
            # log or members may reach the new one.
            await self._forget_group()
        engine = Engine(self.db_path(), me.id, str(user_id), self.keyring)
        await asyncio.to_thread(engine.setup)
        for row in devices:
            if not isinstance(row, dict) or not row.get('id') or not row.get('public_key'):
                continue
            if ident.device_id_for(str(row['public_key'])) != row['id']:
                continue
            fields = {k: row.get(k) for k in ('name', 'public_key', 'platform', 'version', 'addresses',
                                              'added_at', 'added_by', 'removed_at', 'removed_by')}
            fields['role'] = _clean(row.get('role'), ROLES)
            fields['form'] = _clean(row.get('form'), FORMS)
            await asyncio.to_thread(engine.put_device, row['id'], **fields)
        settings = self._settings()
        settings.setdefault('routes', {})[inviter] = [address]
        self.home.save_settings(settings)
        group = {'id': str(answer.get('group')), 'owner': str(user_id), 'joined_at': int(time.time())}
        if fresh:
            # Admitted first, then this device's own things go: a restart in
            # between finishes the clearing before any syncing (start()).
            self.home.save_group({**group, 'fresh_pending': True, 'fresh_operation': secrets.token_hex(16)})
            await self._finish_fresh(self.home.group())
        else:
            self.home.save_group(group)
        await asyncio.to_thread(engine.snapshot)
        # The group's keys come with the welcome, so this device makes none.
        await asyncio.to_thread(self.keyring.join, str(answer.get('group')), answer.get('keys'))
        with contextlib.suppress(Exception):
            await pairing.channel.send({'t': 'joined'})
        await pairing.channel.close()
        await self._enable(self.home.group())
        self.routes_used[inviter] = address
        self.join.update(state='joined', message='')
        self._wake.set()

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
        if device_id in self.channels:
            with contextlib.suppress(BudgetUnavailable):
                await self.budgets.request(self, device_id, {'t': 'budget_retire'})
        self.removed_peers.add(device_id)
        await asyncio.to_thread(self.engine.put_device, device_id, removed_at=_now(), removed_by=me)
        channel = self.channels.get(device_id)
        if channel:
            await self._close_channel(device_id, channel)
        # The removal goes out first, then a new group key the removed device
        # never gets: what's saved from now on is out of its reach. The key
        # itself says so too, for a device that hears of it before the removal.
        async with self.lock:
            captured = await asyncio.to_thread(self.engine.capture)
        if captured:
            await self._push(captured)
            for channel in list(self.channels.values()):
                with contextlib.suppress(Exception):
                    await self._finish_live_send(channel)
        await asyncio.to_thread(self.keyring.new_key, await asyncio.to_thread(self.engine.devices))
        await self._share_keys()
        self._wake.set()

    async def leave(self, user_id: str, group_id: str | None = None) -> list[str]:
        """Leave the group. Returns the names of devices that didn't confirm
        hearing it: they keep listing this one until it is removed there.
        With ``group_id``, only that group (what the person was shown)."""
        self._check_owner(user_id)
        group = self.home.group()
        if group_id is not None and group.get('id') != group_id:
            raise DeviceError('This device is in another device group now. Check it again before leaving.', 409)
        if group.get('fresh_pending'):
            raise DeviceError('This device is finishing its fresh join.', 409)
        if group and not group.get('removed') and self.engine is None and not self._leave_operation:
            # Without its database the departure can't be recorded or sent:
            # the keys and membership stay until it can.
            raise DeviceError(self.unavailable or "Device sync isn't running for this group here, so the other "
                              "devices couldn't hear that it left. Start Cognitrix and try again.", 409)
        if self._leave_operation:
            owner, task = self._leave_operation
            if owner != user_id:
                raise DeviceError("This device's departure belongs to another person on it.", 403)
        else:
            task = asyncio.create_task(self._leave_current_group(user_id, self.generation, group_id))
            self._leave_operation = (user_id, task)
            task.add_done_callback(self._leave_finished)
        # The departure may already be on another device when an HTTP client disconnects.
        return await asyncio.shield(task)

    def _leave_finished(self, task: asyncio.Task[list[str]]) -> None:
        self._leave_operation = None
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error('Could not finish leaving the device group', exc_info=error)

    async def _leave_current_group(self, user_id: str, generation: int, group_id: str | None = None) -> list[str]:
        async with self._group_lock:
            self._check_owner(user_id)
            if group_id is not None and self.home.group().get('id') != group_id:
                raise DeviceError('This device is in another device group now. Check it again before leaving.', 409)
            if generation != self.generation:
                raise DeviceError('The device group changed before this device could leave.', 409)
            return await self._leave_group()

    async def _leave_group(self) -> list[str]:
        untold: list[str] = []
        if self.engine is not None:
            me = self.home.identity().id
            retrying = self._leaving
            self._leaving = True
            self.home.save_group({**self.home.group(), 'leaving': True})
            members = [row for row in await asyncio.to_thread(self.engine.devices)
                       if row['id'] != me and not row.get('removed_at')]
            if members:
                successor = min(members, key=lambda row: (row['id'] not in self.channels,
                                                          row.get('added_at') or '', row['id']))
                await asyncio.to_thread(handoff, self.engine, successor['id'], time.time())
            async with self.lock:
                # What is still waiting to go out is journaled first, then the
                # departure as an entry of its own, so its exact sequence
                # number is known: an acknowledgment counts only once it
                # reaches that, whatever is written afterwards.
                try:
                    await asyncio.to_thread(self.engine.journal_pending)
                except Exception:
                    self._leaving = retrying
                    raise
                # Each departure exchange joins its peer's in-flight write.
                self._pending_push.clear()
                self._saw_leave.clear()
                departure = await asyncio.to_thread(self.engine.departure, _now())
            peers = {d['id'] for d in await asyncio.to_thread(self.engine.devices)
                     if d['id'] != me and not d.get('removed_at')}
            # One deadline for all: each connected device is told on its own,
            # so a slow one holds up nobody else.
            start = time.monotonic()
            try:
                while waiting := peers - self._saw_leave:
                    # A replacement channel needs its own handshake, replay
                    # and receipts even when its first attempt stalled.
                    for peer, channel in self.channels.items():
                        exchange = self._exchanges.get(channel)
                        if peer in waiting and exchange and not exchange.leave_task and departure:
                            exchange.leave_task = asyncio.create_task(
                                self._tell_leaving(peer, channel, exchange, departure))
                    elapsed = time.monotonic() - start
                    # A device with a connection gets the full wait; one
                    # without gets a moment, in case its connection is being
                    # replaced (two devices dialing each other at once).
                    if elapsed >= LEAVE_ACK_WAIT_S or (
                            elapsed >= LEAVE_RECONNECT_S and not waiting & set(self.channels)):
                        break
                    await asyncio.sleep(0.05)
            finally:
                exchanges = list(self._exchanges.values())
                tasks = [s.leave_task for s in exchanges if s.leave_task]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                for exchange in exchanges:
                    exchange.leave_task = None
                    exchange.departure = None
            untold = [str(d.get('name') or d['id']) for d in await asyncio.to_thread(self.engine.devices)
                      if d['id'] != me and not d.get('removed_at') and d['id'] not in self._saw_leave]
            self.home.save_group({**self.home.group(), 'leave_announced': True})
        await self._teardown()
        self._saw_leave.clear()
        return untold

    async def _tell_leaving(self, peer: str, channel: wire.Channel, exchange: _ChannelExchange,
                            departure: dict[str, Any]) -> None:
        try:
            await self._finish_live_send(channel)
            await exchange.greeted.wait()  # includes whole values requested in the first have
            origin, seq = departure['o'], departure['s']
            upto = await asyncio.to_thread(self.engine.vector)
            upto[origin] = seq - 1
            await self._send_missing(peer, channel, exchange.vector, (origin, seq))
            # Older peers use only the contiguous vector in their ACK. Let them
            # cross pruned journal gaps, up to (and excluding) the removal.
            await channel.send({'t': 'caught_up', 'v': upto})
            await self._send_entries(channel, [])
            # Applying an append can request a full value before acknowledging.
            # The reader sends each repair and counts its ACK too. Only after
            # they all land is it safe for this peer to close the connection.
            while exchange.pending or not exchange.greeted.is_set():
                await exchange.greeted.wait()
                if exchange.pending:
                    await exchange.delivered.wait()
            exchange.departure = (origin, seq)
            await self._send_entries(channel, [departure])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - counted as untold unless it reconnects
            logger.info('Could not tell %s this device is leaving: %s', peer, exc)

    async def _stop_leave_exchange(self, channel: wire.Channel) -> None:
        exchange = self._exchanges.pop(channel, None)
        if exchange and exchange.leave_task:
            exchange.leave_task.cancel()
            await asyncio.gather(exchange.leave_task, return_exceptions=True)

    async def _teardown(self) -> None:
        await self._forget_group()
        await self._stop_listener()
        self._leaving = False

    async def _forget_group(self) -> None:
        """Disconnect this group and clear its active sync state and routes.
        Retained task copies remember their former group for a merge rejoin."""
        self._closing = True
        self.generation += 1
        self._republish.clear()
        self.codes.clear()
        if self._db_path is None:
            from cognitrix.devices import chat_merge

            chat_merge.set_active(False)
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        from cognitrix.devices import blobs

        await blobs.cancel_mirror(self)
        for task in list(self._dials):
            task.cancel()
        self._dials.clear()
        for request in self.requests.values():
            if not request['future'].done():
                request['future'].set_result(False)
        for peer, channel in list(self.channels.items()):
            await self._close_channel(peer, channel)
        group = self.home.group()
        engine = self.engine
        if engine is None:
            try:
                path = self.db_path()
            except DeviceError:
                path = ''  # sync never ran on this database: nothing of it to clear
            if path:
                engine = Engine(path, self.home.identity().id, str(group.get('owner') or ''), self.keyring)
        if engine is not None:
            async with self.lock:
                await asyncio.to_thread(engine.teardown, pause_tasks=bool(group and not group.get('tasks_paused')),
                                        group_id=group.get('id'))
        self.engine = None
        # The keys first: a device stopped between the two finds no group
        # with keys left of it (and keys of another group are dropped at
        # the next start anyway, see Keyring.ensure).
        await asyncio.to_thread(self.keyring.forget)
        if self._db_path is None:
            from cognitrix.devices import provider_keys

            await asyncio.to_thread(provider_keys.forget_group)
        self.home.leave_group()
        self.group_removed = False
        self._catchup_peers.clear()
        self._preparing_group = False
        settings = self._settings()
        settings.pop('routes', None)
        settings.pop('peers', None)
        settings.pop('computer', None)  # lent to this group's devices only
        self.home.save_settings(settings)

    async def update_this(self, user_id: str, name: str | None = None, public_address: str | None = None, *,
                          mirror: bool | None = None, mirror_budget_mb: int | None = None) -> None:
        from cognitrix.devices import blobs

        self._check_owner(user_id)
        if name is not None:
            self.home.rename(name)
        settings_changed = False
        settings = self._settings()
        if public_address is not None:
            cleaned = routes.clean(public_address) if public_address.strip() else ''
            if public_address.strip() and not cleaned:
                raise DeviceError("That address doesn't look right.")
            settings['public_address'] = cleaned
            settings_changed = True
        mirror_changed = False
        if mirror is not None:
            settings['mirror'] = bool(mirror)
            settings_changed = True
            mirror_changed = True
        if mirror_budget_mb is not None:
            if isinstance(mirror_budget_mb, bool) or not isinstance(mirror_budget_mb, int) \
                    or not (blobs.MIN_MIRROR_BUDGET_MB <= mirror_budget_mb <= blobs.MAX_MIRROR_BUDGET_MB):
                raise DeviceError(
                    f'Mirror budget must be between {blobs.MIN_MIRROR_BUDGET_MB} MB '
                    f'and {blobs.MAX_MIRROR_BUDGET_MB} MB.',
                    400,
                )
            settings['mirror_budget_mb'] = mirror_budget_mb
            settings_changed = True
            mirror_changed = True
        if settings_changed:
            self.home.save_settings(settings)
        if self.engine is not None:
            await self._publish_self()
            if mirror_changed:
                meta_msg = {'t': 'peer_meta', 'mirror': self.mirror_enabled(),
                            'mirror_budget_mb': self.mirror_budget_mb()}
                for channel in list(self.channels.values()):
                    if getattr(channel, 'supports_blobs', False):
                        with contextlib.suppress(Exception):
                            await channel.send(meta_msg)
                blobs.schedule_mirror(self)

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
                     'port': self.port or self._port(), 'public_address': self._settings().get('public_address', ''),
                     'mirror': self.mirror_enabled(), 'mirror_budget_mb': self.mirror_budget_mb()},
            'unavailable': self.unavailable, 'listen_error': self.listen_error,
            'grouped': bool(group and not group.get('removed')), 'removed': bool(group and group.get('removed')),
            # A removed device's former group (its names and routes) is still
            # its owner's alone.
            'mine': bool(not group or user_id is None or str(group.get('owner')) == str(user_id)),
            'devices': [], 'requests': [], 'join': self.join_status(user_id), 'code_open': False,
        }
        if not out['mine']:
            return out
        out['group_id'] = str(group.get('id') or '') if group else ''
        out['requests'] = self.pending_requests()
        out['code_open'] = bool(self._open_codes())
        if self.engine is None:
            return out
        peers = self._settings().get('peers') or {}
        stats = await asyncio.to_thread(self.engine.stats)
        out['to_collect'] = stats['dirty']
        for row in await asyncio.to_thread(self.engine.devices):
            info = peers.get(row['id']) or {}
            item = {k: row.get(k) for k in ('id', 'name', 'platform', 'version', 'added_at', 'removed_at')}
            item['this'] = row['id'] == me.id
            channel = self.channels.get(row['id'])
            item['online'] = channel is not None
            if channel is not None:
                item['supports_calls'] = channel.supports_calls
                item['supports_blobs'] = channel.supports_blobs
            if item['this']:
                item['mirror'] = self.mirror_enabled()
                item['mirror_budget_mb'] = self.mirror_budget_mb()
            else:
                item['mirror'] = self.is_peer_mirror(row['id'])
                budget = (channel.peer.get('mirror_budget_mb') if channel is not None else None) \
                    or info.get('mirror_budget_mb')
                if isinstance(budget, int) and not isinstance(budget, bool):
                    item['mirror_budget_mb'] = budget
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
            async with http.get(routes.http_url(address, '/hello'), **routes.dial_options(address)) as resp:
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
