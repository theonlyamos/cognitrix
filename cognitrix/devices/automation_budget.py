"""Rolling automation budgets, shared without replicating the runs or their payloads.

The device that first shared a task serializes admissions in its SQLite file.
A peer only publishes its run after that device has durably reserved its slot.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime

from cognitrix.db.sqlite_tuning import SQLITE_CONNECT_TIMEOUT_SECONDS, apply_sqlite_pragmas

WINDOW = 24 * 60 * 60


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)
    apply_sqlite_pragmas(conn)
    return conn


class BudgetUnavailable(RuntimeError):
    status_code = 503


class BudgetFull(RuntimeError):
    status_code = 429


def _binding(db, task_id, origin):
    """Follow durable handoffs; a returning origin cannot reclaim its old grants."""
    if not origin:
        raise BudgetUnavailable('Waiting for the task budget coordinator to sync.')
    rows = db.execute('SELECT id, predecessor, issuer, successor, ready_at FROM automation_budget_handoffs '
                      'WHERE task_id=?', (task_id,))
    steps = {row['predecessor']: row for row in rows}
    predecessor, device, ready_at = '', origin, 0.0
    while (step := steps.pop(predecessor, None)) is not None and step['issuer'] == device:
        predecessor, device = step['id'], step['successor']
        ready_at = max(ready_at, float(step['ready_at']))
    return predecessor, device, ready_at


def _coordinator(db, engine, task_id, origin, now):
    step_id, device, ready_at = _binding(db, task_id, origin)
    if step_id and device == engine.me:
        # Its clock may be ahead of the sender's clock. Wait a full window
        # measured here too, starting when this device first heard the handoff.
        receipt = db.execute('SELECT received_at FROM automation_budget_group_history '
                             'WHERE owner_id=? AND id=?', (engine.owner, step_id)).fetchone()
        if not receipt:
            raise BudgetUnavailable('Waiting for the automation budget handoff.')
        ready_at = max(ready_at, receipt[0] + WINDOW + 1)
    if now < ready_at:
        raise BudgetUnavailable('Waiting for the previous automation budget window to expire.')
    if not db.execute('SELECT 1 FROM syncdevices WHERE id=? AND removed_at IS NULL', (device,)).fetchone():
        raise BudgetUnavailable('Waiting for the automation budget device to hand off its grants.')
    return device


# strftime, not unixepoch(): that needs SQLite 3.38, and Linux builds (the
# engine is built on Ubuntu 22.04) carry 3.37.
NOW_SQL = "CAST(strftime('%s','now') AS INTEGER)"
HISTORY_COLUMNS = ('(group_id TEXT, owner_id TEXT, id TEXT, task_id TEXT, predecessor TEXT, issuer TEXT, '
                   f'successor TEXT, ready_at REAL, received_at INTEGER DEFAULT ({NOW_SQL}), '
                   'PRIMARY KEY(group_id,owner_id,id))')
HISTORY_NAMES = 'group_id,owner_id,id,task_id,predecessor,issuer,successor,ready_at,received_at'


def _history_without_unixepoch(db):
    """Databases made by 0.7.25 and before on a newer SQLite have the table
    with a unixepoch default, which 3.37 can't compile: copy it into one
    without it, receipt times kept."""
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                     "AND name='automation_budget_group_history'").fetchone()
    if not row or 'unixepoch' not in str(row[0] or '').lower():
        return
    db.execute('DROP TABLE IF EXISTS automation_budget_group_history_new')
    db.execute(f'CREATE TABLE automation_budget_group_history_new {HISTORY_COLUMNS}')
    db.execute(f'INSERT INTO automation_budget_group_history_new ({HISTORY_NAMES}) '
               f'SELECT {HISTORY_NAMES} FROM automation_budget_group_history')
    db.execute('DROP TABLE automation_budget_group_history')
    db.execute('ALTER TABLE automation_budget_group_history_new RENAME TO automation_budget_group_history')


def prepare_group(engine, group_id):
    """Keep bindings through a same-group rejoin. Another group has its own budgets."""
    with closing(_connect(engine.db_path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS automation_budget_groups (owner_id TEXT PRIMARY KEY, group_id TEXT)')
        # Preserve a local record of fenced handoffs even when Start fresh
        # deletes replicated rows. A rejoining former coordinator must know
        # it already transferred grants before its first peer connects.
        # Recreated each time, so it never depends on the table's default.
        db.execute('DROP TRIGGER IF EXISTS automation_remember_handoff')
        _history_without_unixepoch(db)
        db.execute(f'CREATE TABLE IF NOT EXISTS automation_budget_group_history {HISTORY_COLUMNS}')
        db.execute('CREATE TRIGGER automation_remember_handoff AFTER INSERT ON automation_budget_handoffs '
                   'BEGIN INSERT OR IGNORE INTO automation_budget_group_history '
                   '(group_id,owner_id,id,task_id,predecessor,issuer,successor,ready_at,received_at) '
                   'SELECT group_id, NEW.owner_id, NEW.id, NEW.task_id, NEW.predecessor, NEW.issuer, '
                   f'NEW.successor, NEW.ready_at, {NOW_SQL} FROM automation_budget_groups '
                   'WHERE owner_id=NEW.owner_id; END')
        previous = db.execute('SELECT group_id FROM automation_budget_groups WHERE owner_id=?', (engine.owner,)).fetchone()
        if previous and previous[0] != group_id:
            db.execute('DELETE FROM automation_budget_handoffs WHERE owner_id=?', (engine.owner,))
            if 'automation_budget_device' in engine.columns(db, 'tasks'):
                db.execute('UPDATE tasks SET automation_budget_device=NULL WHERE owner_id=?', (engine.owner,))
        db.execute('INSERT OR REPLACE INTO automation_budget_groups VALUES (?,?)', (engine.owner, group_id))
        db.execute('INSERT OR IGNORE INTO automation_budget_handoffs '
                   '(owner_id,id,task_id,predecessor,issuer,successor,ready_at) '
                   'SELECT owner_id,id,task_id,predecessor,issuer,successor,ready_at '
                   'FROM automation_budget_group_history WHERE group_id=? AND owner_id=?', (group_id, engine.owner))


def handoff(engine, successor, now):
    """Only the current coordinator can give up its grants. Fence it before sharing the handoff."""
    with closing(_connect(engine.db_path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM syncdevices WHERE id=? AND removed_at IS NULL', (successor,)).fetchone():
            return
        if 'automation_budget_device' not in engine.columns(db, 'tasks'):
            return
        for task in db.execute('SELECT id, automation_budget_device FROM tasks WHERE owner_id=? '
                               'AND automation_budget_device IS NOT NULL', (engine.owner,)):
            previous, device, ready_at = _binding(db, task['id'], task['automation_budget_device'])
            if device == engine.me:
                db.execute('INSERT INTO automation_budget_handoffs '
                           '(id,owner_id,task_id,predecessor,issuer,successor,ready_at) VALUES (?,?,?,?,?,?,?)',
                           (str(uuid.uuid4()), engine.owner, task['id'], previous, device, successor,
                            max(ready_at, now + WINDOW + 1)))


def _destination(engine, task, now):
    with closing(_connect(engine.db_path)) as db:
        db.row_factory = sqlite3.Row
        return _coordinator(db, engine, task.id, task.automation_budget_device, now)


def _attempt(path, task_id, run_id):
    # The durable local task-run head already excludes concurrent launches here.
    # A timeout may have left a grant on the other device. If that attempt never
    # made a local run, retry with its token rather than charging another slot.
    with closing(_connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS automation_budget_attempts '
                   '(task_id TEXT PRIMARY KEY, token TEXT NOT NULL, run_id TEXT NOT NULL)')
        # Consume the token in the transaction that inserts the run, including
        # when the process dies immediately after insertion or history is pruned.
        db.execute('CREATE TRIGGER IF NOT EXISTS automation_budget_consumed AFTER INSERT ON task_runs '
                   'BEGIN DELETE FROM automation_budget_attempts WHERE task_id=NEW.task_id AND run_id=NEW.id; END')
        row = db.execute('SELECT token FROM automation_budget_attempts WHERE task_id=?', (task_id,)).fetchone()
        token = row[0] if row else str(uuid.uuid4())
        db.execute('INSERT OR REPLACE INTO automation_budget_attempts VALUES (?,?,?)', (task_id, token, run_id))
        return token


def _reserve(engine, peer, task_id, token, run_id, now):
    """Check membership, cap and local history in the same transaction as the grant."""
    from cognitrix.db import Model
    from cognitrix.tasks.automation import AUTOMATION_TRIGGER_KINDS, default_max_runs_per_day, settings_daily_cap

    with closing(_connect(engine.db_path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN IMMEDIATE')
        task = db.execute('SELECT automation_budget_device, max_runs_per_day, assigned_agents FROM tasks '
                          'WHERE id=? AND owner_id=? AND deleted_at IS NULL', (task_id, engine.owner)).fetchone()
        if not task:
            return 'unavailable'
        if not db.execute('SELECT 1 FROM syncdevices WHERE id=? AND removed_at IS NULL', (peer,)).fetchone():
            return 'unavailable'
        if _coordinator(db, engine, task_id, task['automation_budget_device'], now) != engine.me:
            return 'unavailable'
        cap = task['max_runs_per_day']
        if not cap and (agents := Model._decode_json(task['assigned_agents'], list)):
            agent = db.execute('SELECT automation FROM agents WHERE id=?', (agents[0],)).fetchone()
            if agent:
                cap = settings_daily_cap(Model._decode_json(agent[0], dict))
        cap = cap or default_max_runs_per_day()

        db.execute('CREATE TABLE IF NOT EXISTS automation_budget_grants '
                   '(task_id TEXT NOT NULL, device TEXT NOT NULL, token TEXT NOT NULL, '
                   'run_id TEXT NOT NULL, admitted REAL NOT NULL, PRIMARY KEY(task_id,device,token))')
        db.execute('DELETE FROM automation_budget_grants WHERE admitted < ?', (now - WINDOW,))
        key = (task_id, peer, token)
        if db.execute('UPDATE automation_budget_grants SET admitted=?,run_id=? '
                      'WHERE task_id=? AND device=? AND token=?', (now, run_id, *key)).rowcount:
            return 'allowed'

        kinds = ','.join('?' for _ in AUTOMATION_TRIGGER_KINDS)
        cutoff = datetime.fromtimestamp(now - WINDOW, UTC).strftime('%Y-%m-%d %H:%M:%S')
        # Count pre-group local runs too. A grant for a local run already present
        # in the history is one admission, even while local and remote calls race.
        recent = db.execute(
            f'SELECT count(*) FROM task_runs r WHERE task_id=? AND trigger_kind IN ({kinds}) '
            'AND datetime(coalesce(queued_at,created_at)) >= ? '
            'AND NOT EXISTS (SELECT 1 FROM automation_budget_grants g '
            'WHERE g.task_id=r.task_id AND g.device=? AND g.run_id=r.id)',
            (task_id, *AUTOMATION_TRIGGER_KINDS, cutoff, engine.me)
        ).fetchone()[0]
        reserved = db.execute('SELECT count(*) FROM automation_budget_grants WHERE task_id=?', (task_id,)).fetchone()[0]
        if recent + reserved >= cap:
            return 'full'
        db.execute('INSERT INTO automation_budget_grants VALUES (?,?,?,?,?)', (*key, run_id, now))
        return 'allowed'


class BudgetRequests:
    """Requests carried by the group's authenticated sync channels."""

    def __init__(self):
        self.pending = {}

    async def request(self, svc, authority, message):
        peer = svc.channels.get(authority)
        if peer is None:
            raise BudgetUnavailable('The automation budget device is offline.')
        nonce = uuid.uuid4().hex
        reply = asyncio.get_running_loop().create_future()
        self.pending[(authority, nonce)] = reply
        try:
            async with asyncio.timeout(5):
                await peer.send({**message, 'request': nonce})
                return await reply
        except (TimeoutError, ConnectionError, OSError) as exc:
            raise BudgetUnavailable('The automation budget device did not reply.') from exc
        finally:
            self.pending.pop((authority, nonce), None)

    async def handle(self, svc, peer, channel, msg):
        nonce = msg.get('request')
        if not isinstance(nonce, str) or len(nonce) > 64:
            return
        if msg['t'] == 'budget_reply':
            reply = self.pending.get((peer, nonce))
            if reply is not None and not reply.done():
                reply.set_result(msg.get('result'))
            return
        if msg['t'] == 'budget_retire':
            # Membership removal can be initiated on any paired device. Send
            # the fenced handoffs before the reply, while this session is open.
            async with svc.lock:
                await asyncio.to_thread(handoff, svc.engine, peer, time.time())
                changes = await asyncio.to_thread(svc.engine.capture)
            if changes:
                await svc._push(changes)
            await svc._send_missing(peer, channel, svc.peer_vectors.get(peer, {}))
            await channel.send({'t': 'budget_reply', 'request': nonce, 'result': 'retired'})
            return
        fields = [msg.get(k) for k in ('task', 'token', 'run')]
        if not all(isinstance(value, str) and 0 < len(value) <= 128 for value in fields):
            return
        try:
            result = await asyncio.to_thread(_reserve, svc.engine, peer, *fields, time.time())
        except (BudgetUnavailable, ValueError, sqlite3.Error):
            result = 'unavailable'
        await channel.send({'t': 'budget_reply', 'request': nonce, 'result': result})


async def admit(task, run_id):
    from cognitrix.devices import identity, service
    from cognitrix.tasks.automation import over_daily_cap

    svc = service._service
    group = (svc.home if svc else identity.home()).group()
    if not group or group.get('removed') or group['owner'] != task.owner_id:
        if await over_daily_cap(task):
            raise BudgetFull('Daily automation run limit reached.')
        return
    if svc is None or svc.engine is None:
        raise BudgetUnavailable('Waiting for the device sync service to start.')
    engine = svc.engine
    if not task.automation_budget_device:
        svc.sync_now()  # First capture assigns the shared budget coordinator.
        raise BudgetUnavailable('Waiting for the task to join the device group.')
    authority = await asyncio.to_thread(_destination, engine, task, time.time())
    if authority != engine.me and authority not in svc.channels:
        raise BudgetUnavailable('The automation budget device is offline.')
    token = await asyncio.to_thread(_attempt, engine.db_path, task.id, run_id)
    if authority == engine.me:
        result = await asyncio.to_thread(_reserve, engine, engine.me, task.id, token, run_id, time.time())
    else:
        result = await svc.budgets.request(svc, authority, {
            't': 'budget_request', 'task': task.id, 'token': token, 'run': run_id,
        })
    if result == 'full':
        raise BudgetFull('Daily automation run limit reached.')
    if result != 'allowed':
        raise BudgetUnavailable('Waiting for the automation budget device.')
