"""The change log: what this device changed, merging what others changed.

Writes to a synced table are noticed by database triggers (so every writer
counts: the web process, the task worker, raw SQL), which only mark the row
as dirty. ``capture`` turns dirty rows into change entries by comparing each
column with what this device last knew about it (``syncstate``), so applying
another device's change never echoes back as a new one.

A change entry::

    {'o': origin device, 's': its sequence number, 'h': clock stamp,
     't': table, 'r': row id, 'b': body}

The body is ``{'del': True}`` or ``{column: change}``, where a change is
``{'v': value}`` (the new value) or, for a list column such as a chat's
messages, ``{'a': [items], 'n': base length, 'k': hash of the base's last
item}`` (items appended to a list the other side already has).

Merging, per column:

- ordinary columns: the later clock stamp wins (hybrid logical clocks, ties
  broken by device id), so two devices that edit different columns of one
  row both keep their edit;
- list columns: items appended on two devices are all kept, ordered by the
  clock of the change that added them (so every device ends with the same
  order); a list rewritten or cut short on purpose (a cleared, rewound or
  compacted chat) goes out as a replacement: the latest one wins, plus items
  appended after it anywhere;
- deletes win over older edits, never over newer ones.

Every entry a device has seen is kept in ``synclog`` so it can pass it on:
a device that only meets the VPS still gets the laptop's changes through it.
An entry is dropped once a newer one for the same row replaces all of it.

``syncseen`` holds, per origin, the sequence number up to which this device
has everything. It only moves past a gap when the device it is catching up
from says it sent everything up to there, so an entry that arrives early (a
live change overtaking a catch-up) never hides the ones before it.

Only the group owner's rows go out, and an incoming entry may only touch the
group owner's rows here: the owner column arrives as ``@me`` and nothing else.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime
from typing import Any

from cognitrix.db.sqlite_tuning import (
    SQLITE_CONNECT_TIMEOUT_SECONDS,
    apply_sqlite_pragmas,
    retry_sqlite_locked_sync,
)
from cognitrix.devices import fresh_join, sealed
from cognitrix.devices.tables import (
    AGENT_PREFIX,
    AGENT_PREFIXED_COLUMNS,
    AGENT_REF_COLUMNS,
    AGENT_REF_LISTS,
    DEVICES_TABLE,
    GROUP_ONLY_TABLES,
    LAST_RUN,
    ME,
    RULES,
    UNKNOWN_DEVICE,
    Rule,
    comment_author,
    rewrite_ref_list,
    strip_server_keys,
    task_principal,
)
from cognitrix.devices.task_deletion import admission_tombstone, receive_tombstone

NEED = object()
_SEALED = object()
SKIP = object()
CAPTURE_BATCH = 500


def _last_run_key(last_run_at: Any, hlc: str) -> tuple[str, str]:
    from cognitrix.tasks.run import format_run_timestamp

    return (format_run_timestamp(last_run_at) or '', str(hlc or ''))


def _entry_last_run_key(body: dict[str, Any], hlc: str) -> tuple[str, str] | None:
    if not any(c in body and isinstance(body[c], dict) and 'v' in body[c] for c in LAST_RUN):
        return None
    at_field = body.get('last_run_at')
    raw_at = at_field.get('v') if isinstance(at_field, dict) and 'v' in at_field else None
    return _last_run_key(raw_at, hlc)


SCHEMA = (
    'CREATE TABLE IF NOT EXISTS syncmeta (key TEXT PRIMARY KEY, value TEXT)',
    'CREATE TABLE IF NOT EXISTS device_callback_bindings (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, '
    'owner_id TEXT NOT NULL, url TEXT NOT NULL, key_id TEXT NOT NULL, UNIQUE(task_id, owner_id, url, key_id))',
    'CREATE TABLE IF NOT EXISTS device_callback_outcomes (run_id TEXT PRIMARY KEY, binding_id TEXT NOT NULL, outcome TEXT NOT NULL)',
    'CREATE TABLE IF NOT EXISTS device_task_history (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, title TEXT)',
    'CREATE TABLE IF NOT EXISTS automation_budget_handoffs (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, '
    'task_id TEXT NOT NULL, predecessor TEXT NOT NULL, issuer TEXT NOT NULL, successor TEXT NOT NULL, '
    'ready_at REAL NOT NULL, UNIQUE(task_id,predecessor))',
    'CREATE TABLE IF NOT EXISTS syncdirty (tbl TEXT NOT NULL, row_id TEXT NOT NULL, PRIMARY KEY (tbl, row_id))',
    'CREATE TABLE IF NOT EXISTS syncstate (tbl TEXT NOT NULL, row_id TEXT NOT NULL, fields TEXT, '
    'deleted TEXT, PRIMARY KEY (tbl, row_id))',
    'CREATE TABLE IF NOT EXISTS synclog (origin TEXT NOT NULL, seq INTEGER NOT NULL, hlc TEXT NOT NULL, '
    'tbl TEXT NOT NULL, row_id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY (origin, seq))',
    'CREATE INDEX IF NOT EXISTS synclog_row ON synclog (tbl, row_id)',
    'CREATE TABLE IF NOT EXISTS syncseen (origin TEXT PRIMARY KEY, seq INTEGER NOT NULL)',
    'CREATE TABLE IF NOT EXISTS syncpeer (peer TEXT NOT NULL, origin TEXT NOT NULL, seq INTEGER NOT NULL, '
    'PRIMARY KEY (peer, origin))',
    'CREATE TABLE IF NOT EXISTS syncneeds (tbl TEXT NOT NULL, row_id TEXT NOT NULL, col TEXT NOT NULL, '
    'PRIMARY KEY (tbl, row_id, col))',
    'CREATE TABLE IF NOT EXISTS syncalias (tbl TEXT NOT NULL, old_id TEXT NOT NULL, new_id TEXT NOT NULL, '
    'PRIMARY KEY (tbl, old_id))',
    'CREATE TABLE IF NOT EXISTS syncblobs (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL DEFAULT 0, '
    "state TEXT NOT NULL DEFAULT 'ready', pinned_offline INTEGER NOT NULL DEFAULT 0, "
    "last_used REAL NOT NULL DEFAULT 0, kind TEXT NOT NULL DEFAULT '', "
    "ref_table TEXT NOT NULL DEFAULT '', ref_id TEXT NOT NULL DEFAULT '')",
    'CREATE INDEX IF NOT EXISTS syncblobs_ref ON syncblobs (ref_table, ref_id)',
    "CREATE TABLE IF NOT EXISTS syncpins (owner_id TEXT NOT NULL DEFAULT '', "
    'ref_table TEXT NOT NULL, ref_id TEXT NOT NULL, created REAL NOT NULL DEFAULT 0, '
    'PRIMARY KEY (owner_id, ref_table, ref_id))',
    'CREATE INDEX IF NOT EXISTS syncpins_ref ON syncpins (ref_table, ref_id)',
    f'CREATE TABLE IF NOT EXISTS {DEVICES_TABLE} (id TEXT PRIMARY KEY, name TEXT, public_key TEXT, '
    'platform TEXT, version TEXT, addresses TEXT, added_at TEXT, added_by TEXT, removed_at TEXT, '
    'removed_by TEXT, created_at TEXT, updated_at TEXT, role TEXT, form TEXT)',
)


def _canon(value: Any) -> str:
    if isinstance(value, bytes):
        value = {'$b': value.hex()}
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)


def vhash(value: Any) -> str:
    return hashlib.sha256(_canon(value).encode('utf-8')).hexdigest()[:24]


def ihash(item: Any) -> str:
    return hashlib.sha256(_canon(item).encode('utf-8')).hexdigest()[:16]


def parse_list(value: Any) -> list | None:
    if isinstance(value, list):
        return value
    if value is None or value == '':
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None
    return None


def item_key(stamp: str, index: int) -> str:
    """Where an appended item sorts among items other devices added at the
    same time: the change's clock, then its place in that change."""
    return f'{stamp}{index:05d}'


def _later(key: str, stamp: str) -> bool:
    """An item added by a change after ``stamp`` (its key starts with that
    change's stamp)."""
    return bool(key) and key[:len(stamp)] > stamp if stamp else bool(key)


def _union(mine: list[tuple[Any, str]], theirs: list[tuple[Any, str]]) -> list[tuple[Any, str]]:
    """Items two devices added to a list, once each, sorted by order key. The
    same item on both sides (same key, or same content) counts once and keeps
    the lower key, so both devices sort it the same way."""
    pool: list[list] = [[x, k] for x, k in mine]
    by_key = {k: i for i, (_, k) in enumerate(mine) if k}
    by_hash: dict[str, list[int]] = {}
    for i, (x, _) in enumerate(mine):
        by_hash.setdefault(ihash(x), []).append(i)
    for item, key in theirs:
        digest = ihash(item)
        if key and key in by_key:
            i = by_key[key]
            if i in by_hash.get(ihash(pool[i][0]), []):
                by_hash[ihash(pool[i][0])].remove(i)
            continue
        free = by_hash.get(digest)
        if free:
            i = free.pop(0)
            keys = [k for k in (pool[i][1], key) if k]
            pool[i][1] = min(keys) if keys else ''
            continue
        pool.append([item, key])
    pool.sort(key=lambda pair: pair[1])  # stable: items without a key keep their place, first
    return [(x, k) for x, k in pool]


def tail_keys(count: int, keys: Any) -> list[str]:
    """Order keys lined up with a list's items (older items without one get '')."""
    keys = [str(k) for k in keys] if isinstance(keys, list) else []
    keys = keys[-count:] if count else []
    return [''] * (count - len(keys)) + keys


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def delete_local_rows(db_path: str, table: str, row_ids: Iterable[str]) -> list[str]:
    """Delete rows on this device only without emitting sync tombstones.

    Removes the rows from ``table`` and clears any resulting ``syncdirty``,
    ``syncstate``, and ``syncneeds`` rows inside one ``BEGIN IMMEDIATE``
    transaction, so a concurrent capture (in this process or another) never
    broadcasts a delete tombstone to paired devices. Rows already deleted
    before this transaction starts are left untouched in sync bookkeeping so an
    explicit user deletion's pending tombstone is never swallowed.
    """
    ids = list(dict.fromkeys(str(rid) for rid in row_ids if rid))
    if not ids:
        return []

    def _run() -> list[str]:
        conn = sqlite3.connect(str(db_path), timeout=SQLITE_CONNECT_TIMEOUT_SECONDS, isolation_level=None)
        apply_sqlite_pragmas(conn)
        deleted: list[str] = []
        try:
            conn.execute('BEGIN IMMEDIATE')
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if table not in tables:
                conn.execute('COMMIT')
                return []
            has_dirty = 'syncdirty' in tables
            has_state = 'syncstate' in tables
            has_needs = 'syncneeds' in tables
            quoted = _q(table)
            for start in range(0, len(ids), 200):
                batch = ids[start:start + 200]
                marks = ', '.join('?' for _ in batch)
                existing = [str(r[0]) for r in conn.execute(
                    f'SELECT id FROM {quoted} WHERE id IN ({marks})', batch
                )]
                if not existing:
                    continue
                emarks = ', '.join('?' for _ in existing)
                conn.execute(f'DELETE FROM {quoted} WHERE id IN ({emarks})', existing)
                if has_dirty:
                    conn.execute(f'DELETE FROM syncdirty WHERE tbl=? AND row_id IN ({emarks})', [table, *existing])
                if has_state:
                    conn.execute(f'DELETE FROM syncstate WHERE tbl=? AND row_id IN ({emarks})', [table, *existing])
                if has_needs:
                    conn.execute(f'DELETE FROM syncneeds WHERE tbl=? AND row_id IN ({emarks})', [table, *existing])
                deleted.extend(existing)
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()
        return deleted

    return retry_sqlite_locked_sync(_run)


class Engine:
    """Sync bookkeeping for one database file. Thread-safe per call (each call
    opens its own connection); callers serialise calls that write."""

    def __init__(self, db_path: str, device_id: str, owner: str, keyring: sealed.Keyring | None = None):
        self.db_path = str(db_path)
        self.me = str(device_id)
        self.owner = str(owner)
        # The device's group keys, for saved sign-ins and provider keys.
        self.keyring = keyring or sealed.default()
        self._columns: dict[str, list[str]] = {}
        # Rows whose files kept on this device must go (deleted or made again
        # on another device): (table, row as it was). See take_dropped().
        self.dropped: list[tuple[str, dict[str, Any]]] = []
        self._last_ms = 0
        self._counter = 0

    # -- plumbing ----------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS, isolation_level=None)
        conn.row_factory = sqlite3.Row
        apply_sqlite_pragmas(conn)
        return conn

    def _tables(self, conn) -> set[str]:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def columns(self, conn, table: str) -> list[str]:
        cols = self._columns.get(table)
        if cols is None:
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info({_q(table)})')]
            if cols:
                self._columns[table] = cols
        return cols

    def _meta(self, conn, key: str, default: str = '') -> str:
        row = conn.execute('SELECT value FROM syncmeta WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def _set_meta(self, conn, key: str, value: str) -> None:
        conn.execute('INSERT OR REPLACE INTO syncmeta (key, value) VALUES (?, ?)', (key, str(value)))

    # -- clock -------------------------------------------------------------

    def _load_clock(self, conn) -> None:
        last = self._meta(conn, 'hlc')
        if last and last[:13].isdigit():
            ms, ctr = int(last[:13]), int(last[13:18] or 0)
            if (ms, ctr) > (self._last_ms, self._counter):
                self._last_ms, self._counter = ms, ctr

    def tick(self, conn) -> str:
        self._load_clock(conn)
        now = int(time.time() * 1000)
        if now > self._last_ms:
            self._last_ms, self._counter = now, 0
        else:
            self._counter += 1
        stamp = f'{self._last_ms:013d}{self._counter:05d}{self.me}'
        self._set_meta(conn, 'hlc', stamp)
        return stamp

    def _observe(self, conn, stamp: str) -> None:
        """Move this device's clock past a stamp seen from another device."""
        if not stamp[:13].isdigit():
            return
        self._load_clock(conn)
        ms, ctr = int(stamp[:13]), int(stamp[13:18] or 0)
        if (ms, ctr) > (self._last_ms, self._counter):
            self._last_ms, self._counter = ms, ctr
            self._set_meta(conn, 'hlc', f'{ms:013d}{ctr:05d}{self.me}')

    # -- setup -------------------------------------------------------------

    def setup(self) -> None:
        """Make the sync tables and the triggers on every synced table there
        is. Safe to run on every start; a table made later gets its triggers
        on the next run."""
        conn = self._conn()
        try:
            conn.execute('BEGIN IMMEDIATE')
            for statement in SCHEMA:
                conn.execute(statement)
            if 'at' not in [r[1] for r in conn.execute('PRAGMA table_info(syncneeds)')]:
                # The stamp of the change a whole value is asked for: an
                # older reply mustn't end the wait (see _apply_one).
                conn.execute("ALTER TABLE syncneeds ADD COLUMN at TEXT NOT NULL DEFAULT ''")
            device_columns = [r[1] for r in conn.execute(f'PRAGMA table_info({DEVICES_TABLE})')]
            for column in ('role', 'form'):
                if column not in device_columns:
                    # What each device is (server or desktop app, laptop or
                    # not): the chat list's usual device and icons.
                    conn.execute(f'ALTER TABLE {DEVICES_TABLE} ADD COLUMN {column} TEXT')
            tables = self._tables(conn)
            if 'tasks' in tables:
                fresh_join.protect_history(conn)
            existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            for table, rule in RULES.items():
                if table not in tables:
                    continue
                self._triggers(conn, table)
                trigger_name = 'sync_ins_' + ''.join(c for c in table if c.isalnum())
                if trigger_name not in existing or table in ('tasks', 'task_triggers'):
                    self._initialize_rule(conn, rule)
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()

    def row_syncs_on(
        self,
        conn: sqlite3.Connection,
        table: str,
        row_id: str,
        *,
        tables: set[str] | None = None,
        single: bool | None = None,
        row: sqlite3.Row | None = None,
    ) -> bool:
        """Connection-reusing variant of ``row_syncs`` for batch callers."""
        rule = RULES.get(table)
        if rule is None:
            return False
        tbls = tables if tables is not None else self._tables(conn)
        if table not in tbls:
            return False
        if row is None:
            row = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (str(row_id),)).fetchone()
        if row is None:
            return False
        is_single = single if single is not None else self._single_person(conn)
        return self._syncs(rule, row, is_single, conn)

    def row_syncs(self, table: str, row_id: str) -> bool:
        """This row goes to the other devices of the group (and so may be
        served to them): the owner's, not kept here (an incognito chat's, a
        task run's), and the row it belongs to goes too."""
        if table not in RULES:
            return False
        conn = self._conn()
        try:
            return self.row_syncs_on(conn, table, row_id)
        finally:
            conn.close()

    def take_dropped(self) -> list[tuple[str, dict[str, Any]]]:
        """Rows whose local files are to be removed, since the last call."""
        out, self.dropped = self.dropped, []
        return out

    def _initialize_rule(self, conn, rule: Rule) -> None:
        """Materialize entries an older version relayed, and publish local rows once."""
        table = rule.table
        key = 'initialized:' + table
        if self._meta(conn, key):
            return
        single = self._single_person(conn)
        # Old peers store unknown tables and acknowledge their sequence numbers.
        # Requesting them from the peer again would skip those entries.
        for stored in conn.execute(
                'SELECT origin, seq, hlc, tbl, row_id, body FROM synclog WHERE tbl=? ORDER BY hlc, origin, seq',
                (table,)).fetchall():
            entry = _entry(stored)
            clean = self._without_local(conn, rule, entry)
            if clean is not entry:
                entry = clean
                conn.execute('UPDATE synclog SET body=? WHERE origin=? AND seq=?',
                             (json.dumps(entry['b']), entry['o'], entry['s']))
            if entry['o'] != self.me:
                self._apply_one(conn, rule, entry, single, [])
        if table in ('tasks', 'task_triggers'):
            self._upgrade_task_rows(conn, rule)
        conn.execute(f'INSERT OR IGNORE INTO syncdirty (tbl, row_id) SELECT ?, id FROM {_q(table)} '
                     'WHERE id IS NOT NULL', (table,))
        self._set_meta(conn, key, '1')

    def _upgrade_task_rows(self, conn, rule: Rule) -> None:
        # A peer that ran the earlier task sync already materialized these
        # rows. Replaying their log alone ignores equal per-column clocks.
        query = (f'SELECT t.*, s.fields AS known_fields FROM {_q(rule.table)} t JOIN syncstate s '
                 f'ON s.tbl=? AND s.row_id=t.id WHERE t.{_q(rule.owner)}=?')
        for row in conn.execute(query, (rule.table, self.owner)).fetchall():
            fields = json.loads(row['known_fields'] or '{}')
            # created_at and the trigger's task_id are assigned at creation.
            # A repair keeps the original clock even when another peer relays it.
            creator = self._field_origin(fields.get('created_at')) or self._field_origin(fields.get('task_id'))
            fallback = row['home_device'] if 'home_device' in row.keys() else None
            # Ambiguous source bindings must never open this device's folder
            # or spend from its own independent budget. The same unknown id
            # remains inert across devices until the owner rebinds the row.
            updates = {col: creator or fallback or UNKNOWN_DEVICE for col in rule.device_defaults
                       if col in row.keys() and not row[col]}
            if updates and creator != self.me:
                # A default inferred on a replica must yield to the original
                # entry, even if that older entry arrives later. It is not
                # a local edit to export over genuine assignments elsewhere.
                state = self._state(conn, rule.table, row['id'])
                for col, value in updates.items():
                    state['fields'][col] = [vhash(value), '0', '', None, '']
                self._save_state(conn, rule.table, row['id'], state)
            local = rule.local_columns(row['kind'] if 'kind' in row.keys() else None)
            if rule.table == 'tasks' and 'callback_url' in row.keys() and row['callback_url'] and not row['callback_key_id']:
                # Earlier task sync copied the URL without its local signing
                # key. It cannot be a usable registration on this install.
                updates['callback_url'] = None
            for col, known in fields.items():
                if col not in row.keys() or not known or vhash(row[col]) != known[0]:
                    continue  # preserve an uncollected edit on this install
                writer = self._field_origin(known)
                if writer and writer != self.me:
                    if col in local:
                        updates[col] = 'pending' if col == 'status' else None
                    else:
                        value = task_principal(rule.table, col, row[col], self.owner, self.me,
                                               outgoing=False, origin=writer)
                        if value != row[col]:
                            updates[col] = value
            if updates:
                sets = ', '.join(f'{_q(col)}=?' for col in updates)
                conn.execute(f'UPDATE {_q(rule.table)} SET {sets} WHERE id=?', [*updates.values(), row['id']])

    @staticmethod
    def _field_origin(field: list | None) -> str:
        if not field or len(field) < 3:
            return ''
        stamp = str(field[1] or '')
        return stamp[18:] if len(stamp) > 18 and stamp[:18].isdigit() else field[2]

    def _without_local(self, conn, rule: Rule, entry: dict[str, Any]) -> dict[str, Any]:
        """Remove fields legacy peers may still send before storing or forwarding."""
        body = entry['b']
        local = rule.local
        if rule.table == 'task_triggers' and ('cursor' in body or 'source_id' in body):
            kind = body.get('kind', {})
            kind = kind.get('v') if isinstance(kind, dict) else None
            if not kind:
                row = conn.execute('SELECT kind FROM task_triggers WHERE id=?', (entry['r'],)).fetchone()
                kind = row[0] if row else None
            # An unclassified partial entry may contain a folder path or OAuth
            # connection. Request the portable value later if the row needs it.
            local = rule.local_columns(kind) if kind else local | {'source_id', 'cursor'}
        if not local.intersection(body):
            return entry
        return {**entry, 'b': {column: value for column, value in body.items() if column not in local}}

    def _triggers(self, conn, table: str) -> None:
        t = _q(table)
        name = ''.join(ch for ch in table if ch.isalnum())
        conn.execute(
            f'CREATE TRIGGER IF NOT EXISTS sync_ins_{name} AFTER INSERT ON {t} WHEN NEW.id IS NOT NULL '
            f"BEGIN INSERT OR IGNORE INTO syncdirty (tbl, row_id) VALUES ('{table}', NEW.id); END")
        conn.execute(
            f'CREATE TRIGGER IF NOT EXISTS sync_upd_{name} AFTER UPDATE ON {t} WHEN NEW.id IS NOT NULL '
            f"BEGIN INSERT OR IGNORE INTO syncdirty (tbl, row_id) VALUES ('{table}', NEW.id); END")
        conn.execute(
            f'CREATE TRIGGER IF NOT EXISTS sync_del_{name} AFTER DELETE ON {t} WHEN OLD.id IS NOT NULL '
            f"BEGIN INSERT OR IGNORE INTO syncdirty (tbl, row_id) VALUES ('{table}', OLD.id); END")

    def snapshot(self) -> int:
        """Mark every row of every synced table, so this device's existing
        things go out as changes (when it starts or joins a group)."""
        conn = self._conn()
        try:
            tables = self._tables(conn)
            total = 0
            for table in RULES:
                if table in tables:
                    cur = conn.execute(
                        f'INSERT OR IGNORE INTO syncdirty (tbl, row_id) SELECT ?, id FROM {_q(table)} '
                        'WHERE id IS NOT NULL', (table,))
                    total += cur.rowcount or 0
            return total
        finally:
            conn.close()

    def drop_owned(self, operation: str | None = None) -> int:
        """Start fresh: delete this person's rows in the synced tables (not the
        devices list), before joining a group."""
        conn = self._conn()
        removed = 0
        try:
            conn.execute('BEGIN IMMEDIATE')
            tables = self._tables(conn)
            if operation and self._meta(conn, 'completed_fresh_join') == operation:
                conn.execute('DELETE FROM device_fresh_join WHERE owner_id=? AND operation=?', (self.owner, operation))
                conn.execute('COMMIT')
                return 0
            if {'tasks', 'task_runs', 'task_run_heads'} <= tables and fresh_join.active_runs(conn, self.owner):
                raise RuntimeError('Finish or cancel active task runs before starting fresh.')
            single = self._single_person(conn)
            # An explicit fresh join discards the previous group's local copies.
            from cognitrix.devices import departure

            departure.resume(conn, None, self.owner, tables)
            if {'tasks', 'task_runs'} <= tables:
                # Fresh join discards the task definitions, but the local run
                # API still needs the original owner to authorize its history.
                conn.execute('INSERT OR IGNORE INTO device_task_history (id, owner_id, title) '
                             'SELECT id, owner_id, title FROM tasks WHERE owner_id=? AND EXISTS '
                             '(SELECT 1 FROM task_runs WHERE task_id=tasks.id)', (self.owner,))
            if 'artifact_pages' in tables:
                page_rule = RULES.get('artifact_pages')
                if page_rule is not None:
                    drop_page_ids = [
                        str(r['id'])
                        for r in conn.execute('SELECT * FROM artifact_pages WHERE owner_id = ?', (self.owner,)).fetchall()
                        if self._syncs(page_rule, r, single, conn)
                    ]
                    if drop_page_ids:
                        for i in range(0, len(drop_page_ids), 500):
                            chunk = drop_page_ids[i:i + 500]
                            marks = ', '.join('?' for _ in chunk)
                            for child_table, child_rule in RULES.items():
                                if child_table in tables and child_rule.parent == ('artifact_pages', 'page_id') \
                                        and not child_rule.owner:
                                    cur = conn.execute(
                                        f'DELETE FROM {_q(child_table)} WHERE page_id IN ({marks})', chunk,
                                    )
                                    removed += cur.rowcount or 0
                            cur = conn.execute(f'DELETE FROM artifact_pages WHERE id IN ({marks})', chunk)
                            removed += cur.rowcount or 0
            if 'produced_files' in tables:
                pf_rule = RULES.get('produced_files')
                if pf_rule is not None:
                    drop_pf_ids = [
                        str(r['id'])
                        for r in conn.execute('SELECT * FROM produced_files WHERE owner_id = ?', (self.owner,)).fetchall()
                        if self._syncs(pf_rule, r, single, conn)
                    ]
                    if drop_pf_ids:
                        for i in range(0, len(drop_pf_ids), 500):
                            chunk = drop_pf_ids[i:i + 500]
                            marks = ', '.join('?' for _ in chunk)
                            cur = conn.execute(f'DELETE FROM produced_files WHERE id IN ({marks})', chunk)
                            removed += cur.rowcount or 0
            for table, rule in RULES.items():
                if table in (DEVICES_TABLE, 'artifact_pages', 'produced_files') or table not in tables or not rule.owner:
                    continue
                cond = f'{_q(rule.owner)} = ?'
                if rule.ownerless and single:
                    cond = f"({cond} OR {_q(rule.owner)} IS NULL OR {_q(rule.owner)} = '')"
                # What is kept on this device only (a sign-in marked so, an
                # incognito chat) has no copy elsewhere to come back from: it
                # stays.
                cols = set(self.columns(conn, table))
                for column in rule.skip_if:
                    if column in cols:
                        cond += f" AND ({_q(column)} IS NULL OR {_q(column)} = 0 OR {_q(column)} = '')"
                cur = conn.execute(f'DELETE FROM {_q(table)} WHERE {cond}', (self.owner,))
                removed += cur.rowcount or 0
            if operation:
                self._set_meta(conn, 'completed_fresh_join', operation)
                conn.execute('DELETE FROM device_fresh_join WHERE owner_id=? AND operation=?', (self.owner, operation))
            conn.execute('DELETE FROM syncdirty')
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()
        return removed

    def _pause_departed_tasks(self, conn, group_id: str | None) -> None:
        """Keep the departing owner's copies for reference; the group still runs them."""
        tables = self._tables(conn)
        others = DEVICES_TABLE in tables and conn.execute(
            f"SELECT 1 FROM {_q(DEVICES_TABLE)} WHERE id != ? AND COALESCE(removed_at, '') = '' LIMIT 1",
            (self.me,)).fetchone()
        if group_id and others:
            from cognitrix.devices import departure

            with departure.remember_pause(conn, group_id, self.owner, tables) as needed:
                if needed:
                    self._pause_task_copies(conn, tables, True)
        else:
            self._pause_task_copies(conn, tables, bool(others))

    def _pause_task_copies(self, conn, tables, others: bool) -> None:
        if others:
            from cognitrix.assistant.proactivity import pause_copied_jobs

            pause_copied_jobs(conn, self.owner, tables)
        if 'tasks' not in tables or 'home_device' not in self.columns(conn, 'tasks'):
            return
        owned = "owner_id = ? AND COALESCE(home_device, '') != ''"
        # A device-local grant already prevents all other copies from
        # dispatching, even when its issuing installation leaves.
        def portable(prefix):
            kind, requester = f'{prefix}authority_kind', f'{prefix}requested_by'
            return (f"COALESCE({kind}, '') != 'api_key' AND "
                    f"(COALESCE({kind}, '') != 'jwt' OR {requester} IS NULL OR {requester} = owner_id)")

        if others and 'task_triggers' in tables:
            # Folder/mail/calendar/GitHub checks are already pinned to their
            # source device. Webhooks run only on delivery.
            conn.execute(f"UPDATE task_triggers SET enabled = 0 WHERE kind IN ('page', 'feed') AND {portable('')} "
                         f"AND task_id IN (SELECT id FROM tasks WHERE {owned})", (self.owner,))
        if others:
            conn.execute(f"UPDATE tasks SET schedule_enabled = 0, next_run_at = NULL WHERE {owned} "
                         f"AND {portable('schedule_')}", (self.owner,))
            conn.execute(f"UPDATE tasks SET wake_pending = 0, wake_at = NULL WHERE {owned} "
                         f"AND {portable('wake_')}", (self.owner,))
        conn.execute(f'UPDATE tasks SET home_device = NULL WHERE {owned}', (self.owner,))

    def pause_departed_tasks(self, group_id: str) -> None:
        conn = self._conn()
        try:
            conn.execute('BEGIN IMMEDIATE')
            self._pause_departed_tasks(conn, group_id)
            conn.execute('COMMIT')
        finally:
            conn.close()

    def resume_group(self, group_id: str) -> None:
        """Restore the retained group's local clocks and undo unchanged departure edits."""
        from cognitrix.devices import departure

        conn = self._conn()
        try:
            conn.execute('BEGIN IMMEDIATE')
            departure.resume(conn, group_id, self.owner, self._tables(conn))
            conn.execute('COMMIT')
        finally:
            conn.close()

    def teardown(self, *, pause_tasks: bool = False, group_id: str | None = None) -> None:
        """Stop tracking writes and clear the active group. The task handoff
        retains the state needed to merge a paused copy back into its group."""
        conn = self._conn()
        try:
            conn.execute('BEGIN IMMEDIATE')
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND "
                                        "(name LIKE 'sync_ins_%' OR name LIKE 'sync_upd_%' OR name LIKE 'sync_del_%')"
                                        ).fetchall():
                conn.execute(f'DROP TRIGGER IF EXISTS {_q(name)}')
            if pause_tasks:
                self._pause_departed_tasks(conn, group_id)
            tables = self._tables(conn)
            for table in ('syncdirty', 'syncstate', 'synclog', 'syncseen', 'syncpeer', 'syncneeds', 'syncalias',
                          DEVICES_TABLE, *GROUP_ONLY_TABLES):
                if table in tables:
                    conn.execute(f'DELETE FROM {_q(table)}')
            # The sequence counter and clock carry on: a device that rejoins
            # under the same id must never reuse numbers its old peers saw.
            if 'syncmeta' in tables:
                conn.execute("DELETE FROM syncmeta WHERE key NOT IN ('seq', 'hlc')")
            conn.execute('COMMIT')
        finally:
            conn.close()

    # -- state ---------------------------------------------------------------

    def _state(self, conn, table: str, row_id: str) -> dict[str, Any]:
        row = conn.execute('SELECT fields, deleted FROM syncstate WHERE tbl=? AND row_id=?',
                           (table, row_id)).fetchone()
        if not row:
            return {'fields': {}, 'deleted': '', 'new': True}
        try:
            fields = json.loads(row[0] or '{}')
        except ValueError:
            fields = {}
        return {'fields': fields if isinstance(fields, dict) else {}, 'deleted': row[1] or '', 'new': False}

    def _save_state(self, conn, table: str, row_id: str, state: dict[str, Any]) -> None:
        conn.execute('INSERT OR REPLACE INTO syncstate (tbl, row_id, fields, deleted) VALUES (?, ?, ?, ?)',
                     (table, row_id, json.dumps(state['fields'], separators=(',', ':')), state['deleted'] or None))

    def _single_person(self, conn) -> bool:
        if 'users' not in self._tables(conn):
            return True
        return (conn.execute('SELECT COUNT(*) FROM users').fetchone()[0] or 0) <= 1

    def _ours(self, rule: Rule, row: sqlite3.Row, single: bool) -> bool:
        if rule.optional_owner:
            try:
                value = row[rule.optional_owner]
            except (IndexError, KeyError):
                return False
            if value not in ('', None, self.owner):
                return False
        if not rule.owner:
            return True
        try:
            value = row[rule.owner]
        except (IndexError, KeyError):
            return False
        if value == self.owner:
            return True
        return bool(rule.ownerless and single and not value)

    def _syncs(self, rule: Rule, row: sqlite3.Row, single: bool, conn=None) -> bool:
        """This row goes to the other devices: it is the group owner's and
        not kept on this device (an incognito chat), and the row it belongs
        to goes too."""
        if not self._ours(rule, row, single):
            return False
        keys = row.keys()
        if any(column in keys and row[column] for column in rule.skip_if):
            return False
        if rule.sync_when is not None and conn is not None:
            if not rule.sync_when(dict(row)):
                return False
        parents = rule.all_parents()
        if parents:
            chosen: tuple[str, str, Any] | None = None
            for table, column in parents:
                if column in keys and row[column]:
                    chosen = (table, column, row[column])
                    break
            if chosen is None:
                return rule.allow_orphan
            if conn is None:
                return True  # checked when it was sent
            table, _column, parent_id = chosen
            parent_rule = RULES.get(table)
            if parent_rule is None or table not in self._tables(conn):
                return False
            parent = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (parent_id,)).fetchone()
            if parent is None or not self._syncs(parent_rule, parent, single, conn):
                return False
        return True

    def _writable(self, rule: Rule, row: sqlite3.Row, single: bool, fields: dict, conn=None) -> bool:
        """Another device's change may touch this row here: it is the group
        owner's by the rules as they are now (an ownerless row only while
        this install has one person), and not one kept on this device."""
        if not self._syncs(rule, row, single):
            return False
        if conn is not None:
            parents = rule.all_parents()
            if parents:
                keys = row.keys()
                for table, column in parents:
                    if column in keys and row[column]:
                        parent_rule = RULES.get(table)
                        if parent_rule is not None and table in self._tables(conn):
                            parent = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row[column],)).fetchone()
                            if parent is not None:
                                return self._syncs(parent_rule, parent, single, conn)
                            return bool(fields) or bool(rule.owner)
                        break
        return True

    def _session_chat_value(self, conn, session_id: str, raw_value: Any) -> Any:
        """Materialize a chat's entries from ``session_messages`` when
        ``sessions.chat`` is empty (a chat saved while sync was off), and strip
        redundant ``outcome.text`` / large inline base64 screenshots before sync."""
        from cognitrix.sessions.blobs import compact_chat_for_storage

        items = parse_list(raw_value)
        if items:
            compacted = compact_chat_for_storage(items)
            return json.dumps(compacted, ensure_ascii=False) if compacted != items else raw_value
        if 'session_messages' not in self._tables(conn):
            return raw_value
        rows = conn.execute(
            'SELECT payload FROM session_messages WHERE session_id=? ORDER BY seq ASC',
            (session_id,),
        ).fetchall()
        if not rows:
            return raw_value
        loaded: list[Any] = []
        for row in rows:
            raw = row[0]
            if isinstance(raw, str):
                try:
                    loaded.append(json.loads(raw))
                except ValueError:
                    continue
            elif isinstance(raw, dict):
                loaded.append(raw)
        if not loaded:
            return raw_value
        return json.dumps(compact_chat_for_storage(loaded), ensure_ascii=False)

    def _sync_session_messages(self, conn, session_id: str, items: list[Any]) -> None:
        """Keep local append-only ``session_messages`` aligned with an incoming
        synced ``sessions.chat`` list inside the same SQLite transaction."""
        if 'session_messages' not in self._tables(conn):
            return
        from cognitrix.sessions.blobs import compact_chat_for_storage
        from cognitrix.sessions.messages import equivalent_entry_digests, is_user_turn_entry

        raw_items = list(items or [])
        items = compact_chat_for_storage(raw_items)
        digests = [ihash(item) for item in items]
        accepted = [
            equivalent_entry_digests(raw_item, item, digest_fn=ihash)
            for raw_item, item in zip(raw_items, items, strict=True)
        ]
        existing = conn.execute(
            'SELECT seq, digest FROM session_messages WHERE session_id=? ORDER BY seq ASC',
            (session_id,),
        ).fetchall()
        common = 0
        for idx, row in enumerate(existing):
            if int(row['seq']) != idx or idx >= len(digests) or str(row['digest'] or '').split(':', 1)[0] not in accepted[idx]:
                break
            common = idx + 1
        if common == len(existing) == len(items):
            return
        if not items:
            conn.execute('DELETE FROM session_messages WHERE session_id=?', (session_id,))
            return
        if common < len(existing):
            if common == 0:
                conn.execute('DELETE FROM session_messages WHERE session_id=?', (session_id,))
            else:
                conn.execute('DELETE FROM session_messages WHERE session_id=? AND seq >= ?', (session_id, common))
                conn.execute(
                    'UPDATE session_messages SET digest=? WHERE session_id=? AND seq=0',
                    (f'{digests[0]}:{uuid.uuid4().hex[:8]}', session_id),
                )
        if common < len(items):
            now = datetime.now().isoformat()
            cols = set(self.columns(conn, 'session_messages'))
            for seq in range(common, len(items)):
                item = items[seq]
                payload = item if isinstance(item, dict) else {'value': item}
                record: dict[str, Any] = {
                    'id': str(uuid.uuid4()),
                    'session_id': session_id,
                    'seq': seq,
                    'role': str(payload.get('role') or ''),
                    'entry_type': str(payload.get('type') or ''),
                    'is_user_turn': 1 if is_user_turn_entry(payload) else 0,
                    'payload': json.dumps(payload, ensure_ascii=False, default=str),
                    'digest': digests[seq],
                    'created_at': now,
                    'updated_at': now,
                }
                row_cols = [c for c in record if c in cols]
                marks = ', '.join('?' for _ in row_cols)
                conn.execute(
                    f'INSERT INTO session_messages ({", ".join(_q(c) for c in row_cols)}) VALUES ({marks})',
                    [record[c] for c in row_cols],
                )

    def _outgoing(self, conn, rule: Rule, column: str, row: sqlite3.Row, *, materialize_chat: bool = True) -> Any:
        value = row[column]
        if materialize_chat and rule.table == 'sessions' and column == 'chat':
            value = self._session_chat_value(conn, str(row['id']), value)
        if rule.table == 'tasks' and column == 'deleted_at' and not value:
            # The local active run can still be opened and cancelled while
            # its durable head already carries the group's admission tombstone.
            return admission_tombstone(conn, row['id']) or value
        if column == rule.owner and value == self.owner:
            return ME
        if column == rule.optional_owner:
            return ME if value == self.owner else ''
        if column in rule.sealed:
            # Sealed afresh with the group key each time it goes (devices/sealed.py).
            return self.keyring.outgoing(value)
        kind = ''
        if column.endswith('authority_id'):
            kind_col = column.removesuffix('id') + 'kind'
            if kind_col in row.keys():
                kind = row[kind_col]
        value = task_principal(rule.table, column, value, self.owner, self.me, outgoing=True, kind=kind)
        value = comment_author(rule.table, column, value, self.owner, self.me, outgoing=True)
        return strip_server_keys(rule.table, column, value)

    def _incoming(self, rule: Rule, column: str, value: Any, single: bool, origin: str) -> Any:
        """A value as stored here; only the group owner can own an incoming row."""
        if column == rule.owner:
            if value == ME:
                return self.owner
            if rule.ownerless and single and not value:
                return value
            return SKIP
        if column == rule.optional_owner:
            if value == ME:
                return self.owner
            if value in ('', None):
                return ''
            return SKIP
        value = task_principal(rule.table, column, value, self.owner, self.me, outgoing=False, origin=origin)
        return comment_author(rule.table, column, value, self.owner, self.me, outgoing=False, origin=origin)

    # -- the log -------------------------------------------------------------

    def _append(self, conn, table: str, row_id: str, stamp: str, body: dict[str, Any]) -> dict[str, Any]:
        seq = int(self._meta(conn, 'seq', '0') or 0) + 1
        self._set_meta(conn, 'seq', str(seq))
        entry = {'o': self.me, 's': seq, 'h': stamp, 't': table, 'r': row_id, 'b': body}
        self._store(conn, entry)
        conn.execute('INSERT OR REPLACE INTO syncseen (origin, seq) VALUES (?, ?)', (self.me, seq))
        return entry

    def _store(self, conn, entry: dict[str, Any]) -> None:
        conn.execute('INSERT OR IGNORE INTO synclog (origin, seq, hlc, tbl, row_id, body) VALUES (?, ?, ?, ?, ?, ?)',
                     (entry['o'], entry['s'], entry['h'], entry['t'], entry['r'],
                      json.dumps(entry['b'], separators=(',', ':'), ensure_ascii=False)))
        self._prune(conn, entry)

    @staticmethod
    def _strippable_columns(rule: Rule | None, old: dict[str, Any], replaced: set[str]) -> set[str]:
        """Columns in an older ``synclog`` body safely superseded by ``replaced``."""
        old_cols = set(old)
        strippable = old_cols & replaced
        if not strippable:
            return set()
        if old_cols <= replaced:
            return old_cols
        if rule is not None:
            for group in rule.atomic:
                if (old_cols & group) - replaced:
                    strippable -= group
            if rule.match:
                strippable -= set(rule.match)
            if rule.match_key is not None:
                strippable -= {'system_prompt', 'name', 'description'}
            if rule.skip_if:
                strippable -= set(rule.skip_if)
            if rule.device_defaults:
                keep = {'created_at', 'title', 'task_id'}
                if rule.owner:
                    keep.add(rule.owner)
                strippable -= keep
            if rule.table == 'task_triggers' and {'source_id', 'cursor'} & (old_cols - strippable):
                strippable.discard('kind')
        return strippable

    def _prune(self, conn, entry: dict[str, Any]) -> None:
        """Drop older entries (or superseded columns inside them) for the same row."""
        body = entry['b']
        whole = 'del' in body
        table = entry['t']
        rule = RULES.get(table)
        lists = rule.lists if rule else frozenset()
        is_tasks = table == 'tasks'
        new_lr_key = _entry_last_run_key(body, entry['h']) if is_tasks else None
        lr_replaced = (
            {c for c in LAST_RUN if c in body and isinstance(body[c], dict) and 'v' in body[c]}
            if new_lr_key is not None
            else set()
        )
        # Scalar columns with 'v' replace older scalar values by HLC.
        # List columns replace older values/appends only when 'rs' (replacement
        # stamp) is present and covers the older entry's HLC.
        scalar_replaced = {
            c for c, f in body.items()
            if c not in lists and not (is_tasks and c in LAST_RUN) and isinstance(f, dict) and 'v' in f
        }
        list_replaced = {
            c: str(f['rs']) for c, f in body.items()
            if c in lists and isinstance(f, dict) and 'v' in f and f.get('rs')
        }
        if not whole and not scalar_replaced and not list_replaced and not lr_replaced:
            return
        rows = conn.execute('SELECT origin, seq, hlc, body FROM synclog WHERE tbl=? AND row_id=? AND hlc < ?',
                            (table, entry['r'], entry['h'])).fetchall()
        for row in rows:
            if (row[0], row[1]) == (entry['o'], entry['s']):
                continue
            try:
                old = json.loads(row[3])
            except ValueError:
                old = {}
            if whole:
                conn.execute('DELETE FROM synclog WHERE origin=? AND seq=?', (row[0], row[1]))
                continue
            if not old or 'del' in old:
                continue
            old_hlc = str(row[2] or '')
            replaced = set(scalar_replaced) | {c for c, rs in list_replaced.items() if rs >= old_hlc}
            if lr_replaced:
                old_lr_key = _entry_last_run_key(old, old_hlc)
                if old_lr_key is not None and new_lr_key is not None and new_lr_key > old_lr_key:
                    replaced |= lr_replaced
            if not replaced:
                continue
            if set(old) <= replaced:
                conn.execute('DELETE FROM synclog WHERE origin=? AND seq=?', (row[0], row[1]))
                continue
            if table == DEVICES_TABLE:
                continue
            strippable = self._strippable_columns(rule, old, replaced)
            if not strippable:
                continue
            trimmed = {k: v for k, v in old.items() if k not in strippable}
            if not trimmed:
                conn.execute('DELETE FROM synclog WHERE origin=? AND seq=?', (row[0], row[1]))
            else:
                # Write-side in-place stripping immediately reclaims meaningful payload
                # bloat (e.g. superseded chat snapshots) without churning tiny entries;
                # periodic compact() cleans up any remaining small superseded columns.
                dropped_size = sum(
                    len(json.dumps(old[k], separators=(',', ':'), ensure_ascii=False))
                    for k in strippable
                )
                if dropped_size < 512:
                    continue
                conn.execute(
                    'UPDATE synclog SET body=? WHERE origin=? AND seq=?',
                    (json.dumps(trimmed, separators=(',', ':'), ensure_ascii=False), row[0], row[1]),
                )

    def record_peer_vector(self, peer: str, vector: dict[str, int]) -> None:
        """Persist the monotonic sequence watermarks a peer has acknowledged."""
        peer_id = str(peer or '').strip()
        if not peer_id or peer_id == self.me or not isinstance(vector, dict) or not vector:
            return
        pairs = [
            (peer_id, str(origin), int(seq))
            for origin, seq in vector.items()
            if isinstance(origin, str) and origin and isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0
        ]
        if not pairs:
            return

        def _write() -> None:
            conn = self._conn()
            try:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute(
                    'CREATE TABLE IF NOT EXISTS syncpeer '
                    '(peer TEXT NOT NULL, origin TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY (peer, origin))'
                )
                conn.executemany(
                    'INSERT INTO syncpeer (peer, origin, seq) VALUES (?, ?, ?) '
                    'ON CONFLICT (peer, origin) DO UPDATE SET seq = MAX(syncpeer.seq, excluded.seq)',
                    pairs,
                )
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            finally:
                conn.close()

        retry_sqlite_locked_sync(_write)

    def _peer_floors(self, conn) -> dict[str, int]:
        """Per-origin sequence watermark acknowledged by this node and every active peer."""
        local_seen = {str(r[0]): int(r[1]) for r in conn.execute('SELECT origin, seq FROM syncseen')}
        tables = self._tables(conn)
        active_peers: list[str] = []
        if DEVICES_TABLE in tables:
            active_peers = [
                str(r[0]) for r in conn.execute(
                    f"SELECT id FROM {_q(DEVICES_TABLE)} WHERE id != ? AND COALESCE(removed_at, '') = ''",
                    (self.me,),
                )
            ]
        if not active_peers:
            return local_seen
        peer_vecs: dict[str, dict[str, int]] = {}
        if 'syncpeer' in tables:
            for peer_id, origin, seq in conn.execute('SELECT peer, origin, seq FROM syncpeer'):
                peer_vecs.setdefault(str(peer_id), {})[str(origin)] = int(seq)
        origins = {str(r[0]) for r in conn.execute('SELECT DISTINCT origin FROM synclog')} | set(local_seen)
        floors: dict[str, int] = {}
        for origin in origins:
            floors[origin] = min(
                local_seen.get(origin, 0),
                *(peer_vecs.get(peer_id, {}).get(origin, 0) for peer_id in active_peers),
            )
        return floors

    @staticmethod
    def _plan_pass1(
        rule: Rule | None,
        parsed: list[list[Any]],
    ) -> tuple[list[tuple[str, int]], list[tuple[str, int, dict[str, Any]]], list[list[Any]]]:
        """Compute Pass 1 superseded-column deletes/updates in memory."""
        lists = rule.lists if rule else frozenset()
        is_tasks = rule is not None and rule.table == 'tasks'
        del_hlc: str | None = None
        scalar_max: dict[str, str] = {}
        last_run_max: dict[str, tuple[str, str]] = {}
        list_rs_max: dict[str, tuple[str, str]] = {}
        deletes: list[tuple[str, int]] = []
        updates: list[tuple[str, int, dict[str, Any]]] = []
        surviving: list[list[Any]] = []
        for item in reversed(parsed):
            origin, seq, hlc, body = item[0], item[1], item[2], item[3]
            if del_hlc is not None and hlc < del_hlc:
                deletes.append((origin, seq))
                continue
            if 'del' in body:
                if del_hlc is None or hlc > del_hlc:
                    del_hlc = hlc
                surviving.append([origin, seq, hlc, body])
                continue
            replaced = {c for c, max_h in scalar_max.items() if max_h > hlc}
            entry_lr_key = _entry_last_run_key(body, hlc) if is_tasks else None
            if entry_lr_key is not None:
                for c, max_key in last_run_max.items():
                    if max_key[1] > hlc and max_key > entry_lr_key:
                        replaced.add(c)
            for c, (max_h, max_rs) in list_rs_max.items():
                if max_h > hlc and max_rs >= hlc:
                    replaced.add(c)
            if replaced and body:
                strippable = Engine._strippable_columns(rule, body, replaced)
                if strippable:
                    trimmed = {k: v for k, v in body.items() if k not in strippable}
                    if not trimmed:
                        deletes.append((origin, seq))
                        continue
                    updates.append((origin, seq, trimmed))
                    body = trimmed
            for c, f in body.items():
                if not isinstance(f, dict) or 'v' not in f:
                    continue
                if c in lists:
                    rs = str(f.get('rs') or '')
                    if rs:
                        prev_pair = list_rs_max.get(c)
                        if prev_pair is None or (hlc, rs) > prev_pair:
                            list_rs_max[c] = (hlc, rs)
                elif is_tasks and c in LAST_RUN:
                    if entry_lr_key is not None:
                        prev_key = last_run_max.get(c)
                        if prev_key is None or entry_lr_key > prev_key:
                            last_run_max[c] = entry_lr_key
                else:
                    prev_h = scalar_max.get(c, '')
                    if hlc > prev_h:
                        scalar_max[c] = hlc
            surviving.append([origin, seq, hlc, body])
        surviving.reverse()
        return deletes, updates, surviving

    def _meta_json(self, conn, key: str, default: Any) -> Any:
        raw = self._meta(conn, key)
        if not raw:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    def _load_group_entries(self, conn, tbl: str, row_id: str) -> list[list[Any]]:
        rows = conn.execute(
            'SELECT origin, seq, hlc, body FROM synclog WHERE tbl=? AND row_id=? '
            'ORDER BY hlc ASC, origin ASC, seq ASC',
            (tbl, row_id),
        ).fetchall()
        parsed: list[list[Any]] = []
        for r in rows:
            try:
                b = json.loads(r[3])
            except ValueError:
                b = {}
            parsed.append([str(r[0]), int(r[1]), str(r[2] or ''), b])
        return parsed

    def _apply_compact_batch(
        self,
        batch_work: list[tuple[str, str, dict[str, tuple[str, Any]]]],
    ) -> tuple[int, int, int]:
        """Apply verified Pass 1 / pre-materialized Pass 2 mutations for one
        small batch of groups inside a short ``BEGIN IMMEDIATE`` transaction."""
        def _write() -> tuple[int, int, int]:
            stripped = 0
            deleted = 0
            coalesced = 0
            conn = self._conn()
            try:
                conn.execute('BEGIN IMMEDIATE')
                tables = self._tables(conn)
                if 'synclog' not in tables:
                    conn.execute('COMMIT')
                    return 0, 0, 0
                floors = self._peer_floors(conn)
                for tbl, row_id, precomputed in batch_work:
                    rule = RULES.get(tbl)
                    parsed = self._load_group_entries(conn, tbl, row_id)
                    if len(parsed) < 2:
                        continue
                    p1_deletes, p1_updates, surviving = self._plan_pass1(rule, parsed)
                    for origin, seq in p1_deletes:
                        conn.execute('DELETE FROM synclog WHERE origin=? AND seq=?', (origin, seq))
                        deleted += 1
                    for origin, seq, trimmed in p1_updates:
                        conn.execute(
                            'UPDATE synclog SET body=? WHERE origin=? AND seq=?',
                            (json.dumps(trimmed, separators=(',', ':'), ensure_ascii=False), origin, seq),
                        )
                        stripped += 1

                    if (
                        not precomputed
                        or rule is None
                        or not rule.lists
                        or tbl not in tables
                        or len(surviving) < 2
                        or any('del' in item[3] for item in surviving)
                    ):
                        continue
                    if not all(item[1] <= floors.get(item[0], 0) for item in surviving):
                        continue
                    if conn.execute('SELECT 1 FROM syncdirty WHERE tbl=? AND row_id=?', (tbl, row_id)).fetchone():
                        continue
                    if conn.execute('SELECT 1 FROM syncneeds WHERE tbl=? AND row_id=?', (tbl, row_id)).fetchone():
                        continue
                    state = self._state(conn, tbl, row_id)
                    if state['deleted']:
                        continue
                    for col, (expected_hash, current_val) in precomputed.items():
                        touching = [item for item in surviving if col in item[3]]
                        if len(touching) < 2:
                            continue
                        prev = state['fields'].get(col)
                        if not prev or prev[0] != expected_hash:
                            continue
                        change: dict[str, Any] = {'v': current_val}
                        if len(prev) > 5 and prev[5]:
                            change['q'] = prev[5]
                        if len(prev) > 7 and prev[7]:
                            change['rs'] = prev[7]
                        newest = touching[-1]
                        newest[3] = {**newest[3], col: change}
                        conn.execute(
                            'UPDATE synclog SET body=? WHERE origin=? AND seq=?',
                            (json.dumps(newest[3], separators=(',', ':'), ensure_ascii=False), newest[0], newest[1]),
                        )
                        for older in touching[:-1]:
                            trimmed = {k: v for k, v in older[3].items() if k != col}
                            if not trimmed:
                                conn.execute('DELETE FROM synclog WHERE origin=? AND seq=?', (older[0], older[1]))
                                older[3] = {}
                                deleted += 1
                            else:
                                conn.execute(
                                    'UPDATE synclog SET body=? WHERE origin=? AND seq=?',
                                    (json.dumps(trimmed, separators=(',', ':'), ensure_ascii=False), older[0], older[1]),
                                )
                                older[3] = trimmed
                                stripped += 1
                        coalesced += 1
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            finally:
                conn.close()
            return stripped, deleted, coalesced

        return retry_sqlite_locked_sync(_write)

    @staticmethod
    def _advance_from_bounds(bounds: list[tuple[int, int]], done_count: int) -> int | None:
        reached: int | None = None
        for req_idx, seq in bounds:
            if req_idx < done_count:
                reached = seq
            else:
                break
        return reached

    def compact(
        self,
        *,
        max_groups: int = 100,
        batch_size: int = 10,
        time_budget_s: float = 2.0,
        pass2_time_budget_s: float | None = None,
    ) -> dict[str, int]:
        """Compact superseded ``synclog`` payloads and coalesce caught-up list chains.

        Candidate discovery and Pass 2 chat materialization run outside any write
        lock; mutations commit in small batches of ``batch_size`` groups with
        optimistic re-checks under short ``BEGIN IMMEDIATE`` transactions.
        Watermarks persisted in ``syncmeta`` skip already-compacted groups until
        newer entries arrive or peer ack floors advance, and Pass 2 enforces a
        wall-clock time budget so background compaction never starves writers.
        """
        limit = max(1, int(max_groups))
        chunk_size = max(1, int(batch_size))
        started = time.monotonic()
        total_deadline = started + max(0.0, float(time_budget_s))
        p2_budget = max(0.0, float(time_budget_s if pass2_time_budget_s is None else pass2_time_budget_s))
        pass2_deadline = started + p2_budget

        # Phase 1: discover candidate groups OUTSIDE any write lock.
        candidates: list[tuple[str, str]] = []
        group_index: dict[tuple[str, str], int] = {}
        has_more_init = False
        pass1_origin_bounds: dict[str, list[tuple[int, int]]] = {}
        pass2_origin_bounds: dict[str, list[tuple[int, int]]] = {}

        def _collect_origin_bounds(rows_iter, target_seq: int) -> tuple[list[tuple[int, int]], bool]:
            req = -1
            truncated = False
            bounds: list[tuple[int, int]] = []
            for seq, tbl, row_id in rows_iter:
                key = (str(tbl), str(row_id))
                idx = group_index.get(key)
                if idx is None:
                    if len(candidates) >= limit:
                        truncated = True
                        break
                    idx = len(candidates)
                    group_index[key] = idx
                    candidates.append(key)
                if idx > req:
                    req = idx
                seq_i = int(seq)
                if bounds and bounds[-1][0] == req:
                    bounds[-1] = (req, seq_i)
                else:
                    bounds.append((req, seq_i))
            if not truncated:
                if bounds and bounds[-1][0] == req:
                    bounds[-1] = (req, target_seq)
                else:
                    bounds.append((req, target_seq))
            return bounds, truncated

        read_conn = self._conn()
        try:
            tables = self._tables(read_conn)
            if 'synclog' not in tables:
                return {'stripped': 0, 'deleted': 0, 'coalesced': 0, 'groups_scanned': 0}
            current_max_vec = {
                str(r[0]): int(r[1])
                for r in read_conn.execute('SELECT origin, MAX(seq) FROM synclog GROUP BY origin')
            }
            floors = self._peer_floors(read_conn)
            init_done = self._meta(read_conn, 'compact_init_done') == '1'
            init_pass2_incomplete = self._meta(read_conn, 'compact_init_pass2_incomplete') == '1'
            pass1_vec: dict[str, int] = dict(self._meta_json(read_conn, 'compact_pass1_vec', {}) or {})
            pass2_floors: dict[str, int] = dict(self._meta_json(read_conn, 'compact_pass2_floors', {}) or {})

            if not init_done:
                cursor = self._meta_json(read_conn, 'compact_init_cursor', None)
                if isinstance(cursor, list) and len(cursor) == 2:
                    rows = read_conn.execute(
                        'SELECT tbl, row_id FROM synclog '
                        'WHERE tbl != ? AND (tbl > ? OR (tbl = ? AND row_id > ?)) '
                        'GROUP BY tbl, row_id HAVING COUNT(*) > 1 '
                        'ORDER BY tbl ASC, row_id ASC LIMIT ?',
                        (DEVICES_TABLE, str(cursor[0]), str(cursor[0]), str(cursor[1]), limit + 1),
                    ).fetchall()
                else:
                    rows = read_conn.execute(
                        'SELECT tbl, row_id FROM synclog WHERE tbl != ? '
                        'GROUP BY tbl, row_id HAVING COUNT(*) > 1 '
                        'ORDER BY tbl ASC, row_id ASC LIMIT ?',
                        (DEVICES_TABLE, limit + 1),
                    ).fetchall()
                has_more_init = len(rows) > limit
                candidates = [(str(r[0]), str(r[1])) for r in rows[:limit]]
            else:
                for origin, max_seq in sorted(current_max_vec.items()):
                    prev_seq = int(pass1_vec.get(origin, 0) or 0)
                    if max_seq <= prev_seq:
                        continue
                    bounds, truncated_origin = _collect_origin_bounds(
                        read_conn.execute(
                            'SELECT seq, tbl, row_id FROM synclog '
                            'WHERE origin = ? AND seq > ? AND seq <= ? AND tbl != ? '
                            'ORDER BY seq ASC',
                            (origin, prev_seq, max_seq, DEVICES_TABLE),
                        ),
                        max_seq,
                    )
                    if bounds:
                        pass1_origin_bounds[origin] = bounds
                    if truncated_origin:
                        break

                list_tables = sorted(t for t, r in RULES.items() if r.lists and t in tables)
                if list_tables:
                    marks = ', '.join('?' for _ in list_tables)
                    for origin, cur_floor in sorted(floors.items()):
                        prev_floor = int(pass2_floors.get(origin, 0) or 0)
                        if cur_floor <= prev_floor:
                            continue
                        bounds, truncated_origin = _collect_origin_bounds(
                            read_conn.execute(
                                f'SELECT seq, tbl, row_id FROM synclog '
                                f'WHERE origin = ? AND seq > ? AND seq <= ? AND tbl IN ({marks}) '
                                f'ORDER BY seq ASC',
                                (origin, prev_floor, cur_floor, *list_tables),
                            ),
                            cur_floor,
                        )
                        if bounds:
                            pass2_origin_bounds[origin] = bounds
                        if truncated_origin:
                            break
                else:
                    for origin, cur_floor in sorted(floors.items()):
                        prev_floor = int(pass2_floors.get(origin, 0) or 0)
                        if cur_floor > prev_floor:
                            pass2_origin_bounds[origin] = [(-1, cur_floor)]

            # Phase 2: plan Pass 1 and materialize Pass 2 outside the write lock,
            # committing mutations in small batches of ``chunk_size`` groups.
            stripped = 0
            deleted = 0
            coalesced = 0
            groups_scanned = 0
            processed_groups: list[tuple[str, str]] = []
            time_truncated = False
            pass2_truncated = False
            pass2_done_count = 0
            pass2_attempted = 0

            for offset in range(0, len(candidates), chunk_size):
                if groups_scanned > 0 and time.monotonic() >= total_deadline:
                    time_truncated = True
                    break
                chunk = candidates[offset:offset + chunk_size]
                batch_work: list[tuple[str, str, dict[str, tuple[str, Any]]]] = []
                for tbl, row_id in chunk:
                    if groups_scanned > 0 and time.monotonic() >= total_deadline:
                        time_truncated = True
                        break
                    groups_scanned += 1
                    processed_groups.append((tbl, row_id))
                    rule = RULES.get(tbl)
                    parsed = self._load_group_entries(read_conn, tbl, row_id)
                    if len(parsed) < 2:
                        if not pass2_truncated:
                            pass2_done_count = groups_scanned
                        continue
                    p1_deletes, p1_updates, surviving = self._plan_pass1(rule, parsed)
                    precomputed: dict[str, tuple[str, Any]] = {}
                    if (
                        not pass2_truncated
                        and rule is not None
                        and rule.lists
                        and tbl in tables
                        and len(surviving) >= 2
                        and not any('del' in item[3] for item in surviving)
                        and all(item[1] <= floors.get(item[0], 0) for item in surviving)
                    ):
                        if (
                            not read_conn.execute('SELECT 1 FROM syncdirty WHERE tbl=? AND row_id=?', (tbl, row_id)).fetchone()
                            and not read_conn.execute('SELECT 1 FROM syncneeds WHERE tbl=? AND row_id=?', (tbl, row_id)).fetchone()
                        ):
                            row = read_conn.execute(f'SELECT * FROM {_q(tbl)} WHERE id=?', (row_id,)).fetchone()
                            state = self._state(read_conn, tbl, row_id) if row is not None else None
                            if row is not None and state is not None and not state['deleted']:
                                group_pass2_eligible = False
                                for col in rule.lists:
                                    touching = [item for item in surviving if col in item[3]]
                                    if len(touching) < 2:
                                        continue
                                    prev = state['fields'].get(col)
                                    if not prev:
                                        continue
                                    if (p2_budget <= 0.0 or pass2_attempted > 0) and time.monotonic() >= pass2_deadline:
                                        pass2_truncated = True
                                        break
                                    group_pass2_eligible = True
                                    current_val = self._outgoing(read_conn, rule, col, row, materialize_chat=True)
                                    if vhash(current_val) == prev[0]:
                                        precomputed[col] = (prev[0], current_val)
                                if group_pass2_eligible and not pass2_truncated:
                                    pass2_attempted += 1
                    if not pass2_truncated:
                        pass2_done_count = groups_scanned
                    if p1_deletes or p1_updates or precomputed:
                        batch_work.append((tbl, row_id, precomputed))

                if batch_work:
                    s_n, d_n, c_n = self._apply_compact_batch(batch_work)
                    stripped += s_n
                    deleted += d_n
                    coalesced += c_n
                if time_truncated:
                    break
        finally:
            read_conn.close()

        # Phase 3: persist compaction watermarks (and prune removed syncpeer rows)
        # only when watermark state changed, in a tiny short transaction.
        meta_updates: dict[str, str] = {}
        if not init_done:
            if has_more_init or time_truncated:
                if processed_groups:
                    meta_updates['compact_init_cursor'] = json.dumps(list(processed_groups[-1]))
                if pass2_truncated and not init_pass2_incomplete:
                    meta_updates['compact_init_pass2_incomplete'] = '1'
            else:
                meta_updates['compact_init_done'] = '1'
                meta_updates['compact_init_cursor'] = ''
                if init_pass2_incomplete:
                    meta_updates['compact_init_pass2_incomplete'] = ''
                meta_updates['compact_pass1_vec'] = json.dumps(current_max_vec, sort_keys=True)
                meta_updates['compact_pass2_floors'] = json.dumps(
                    {} if (pass2_truncated or init_pass2_incomplete) else floors, sort_keys=True
                )
        else:
            pass1_done_count = len(processed_groups)
            if pass1_origin_bounds:
                next_pass1 = {**pass1_vec}
                for origin, bounds in pass1_origin_bounds.items():
                    reached = self._advance_from_bounds(bounds, pass1_done_count)
                    if reached is not None:
                        next_pass1[origin] = max(int(next_pass1.get(origin, 0) or 0), int(reached))
                if next_pass1 != pass1_vec:
                    meta_updates['compact_pass1_vec'] = json.dumps(next_pass1, sort_keys=True)
            if pass2_origin_bounds:
                next_pass2 = {**pass2_floors}
                for origin, bounds in pass2_origin_bounds.items():
                    reached = self._advance_from_bounds(bounds, pass2_done_count)
                    if reached is not None:
                        next_pass2[origin] = max(int(next_pass2.get(origin, 0) or 0), int(reached))
                if next_pass2 != pass2_floors:
                    meta_updates['compact_pass2_floors'] = json.dumps(next_pass2, sort_keys=True)

        if meta_updates:
            def _save_meta() -> None:
                conn = self._conn()
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    t_names = self._tables(conn)
                    if 'syncpeer' in t_names and DEVICES_TABLE in t_names:
                        conn.execute(
                            f"DELETE FROM syncpeer WHERE peer IN "
                            f"(SELECT id FROM {_q(DEVICES_TABLE)} WHERE COALESCE(removed_at, '') != '')"
                        )
                    for k, v in meta_updates.items():
                        self._set_meta(conn, k, v)
                    conn.execute('COMMIT')
                except BaseException:
                    conn.execute('ROLLBACK')
                    raise
                finally:
                    conn.close()

            retry_sqlite_locked_sync(_save_meta)

        return {
            'stripped': stripped,
            'deleted': deleted,
            'coalesced': coalesced,
            'groups_scanned': groups_scanned,
        }

    def was_deleted(self, table: str, row_id: str) -> bool:
        """Sync recorded this row as deleted (here or on another device)."""
        conn = self._conn()
        try:
            return bool(self._state(conn, table, row_id)['deleted'])
        finally:
            conn.close()

    def vector(self) -> dict[str, int]:
        conn = self._conn()
        try:
            return {r[0]: int(r[1]) for r in conn.execute('SELECT origin, seq FROM syncseen')}
        finally:
            conn.close()

    def entries_after(self, vector: dict[str, int], limit: int = 200,
                      skip_origin: str = '') -> list[dict[str, Any]]:
        """Entries a device with ``vector`` hasn't seen, oldest first per origin."""
        conn = self._conn()
        out: list[dict[str, Any]] = []
        try:
            origins = [r[0] for r in conn.execute('SELECT DISTINCT origin FROM synclog ORDER BY origin')]
            for origin in origins:
                if origin == skip_origin:
                    continue
                left = limit - len(out)
                if left <= 0:
                    break
                after = int((vector or {}).get(origin, 0) or 0)
                for r in conn.execute('SELECT origin, seq, hlc, tbl, row_id, body FROM synclog '
                                      'WHERE origin=? AND seq>? ORDER BY seq LIMIT ?', (origin, after, left)):
                    out.append(_entry(r))
            return out
        finally:
            conn.close()

    def waiting_for(self, vector: dict[str, int]) -> int:
        """How many of this device's own entries a device with ``vector`` lacks."""
        conn = self._conn()
        try:
            after = int((vector or {}).get(self.me, 0) or 0)
            return conn.execute('SELECT COUNT(*) FROM synclog WHERE origin=? AND seq>?', (self.me, after)).fetchone()[0]
        finally:
            conn.close()

    def needs(self) -> list[tuple[str, str, str]]:
        """Columns still waiting for a whole value from another device."""
        conn = self._conn()
        try:
            return [tuple(r) for r in conn.execute('SELECT tbl, row_id, col FROM syncneeds')]
        finally:
            conn.close()

    def dirty_count(self) -> int:
        conn = self._conn()
        try:
            return conn.execute('SELECT COUNT(*) FROM syncdirty').fetchone()[0]
        finally:
            conn.close()

    # -- capture -------------------------------------------------------------

    def capture(self, limit: int | None = CAPTURE_BATCH) -> list[dict[str, Any]]:
        """Turn dirty rows into this device's change entries."""
        def _run() -> list[dict[str, Any]]:
            conn = self._conn()
            try:
                conn.execute('BEGIN IMMEDIATE')
                out = self._capture_locked(conn, limit)
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            finally:
                conn.close()
            return out

        return retry_sqlite_locked_sync(_run)

    def journal_pending(self) -> None:
        """Journal the dirty rows present when Leave starts, one batch at a time."""
        with closing(self._conn()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            while conn.execute('SELECT 1 FROM syncdirty LIMIT 1').fetchone():
                self._capture_locked(conn, CAPTURE_BATCH)

    def capture_row(self, table: str, row_id: str) -> dict[str, Any] | None:
        """Turn one row's pending change into an entry now, whatever else is
        waiting: the caller learns that change's exact sequence number."""
        rule = RULES.get(table)
        if rule is None:
            return None

        def _run() -> dict[str, Any] | None:
            conn = self._conn()
            try:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute('DELETE FROM syncdirty WHERE tbl=? AND row_id=?', (table, row_id))
                entry = self._capture_row(conn, rule, row_id, self._single_person(conn))
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            finally:
                conn.close()
            return entry

        return retry_sqlite_locked_sync(_run)

    def _capture_locked(self, conn, limit: int | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        sql = 'SELECT tbl, row_id FROM syncdirty' + (' LIMIT ?' if limit else '')
        dirty = conn.execute(sql, (limit,) if limit else ()).fetchall()
        if not dirty:
            return out
        single = self._single_person(conn)
        tables = self._tables(conn)
        for table, row_id in dirty:
            conn.execute('DELETE FROM syncdirty WHERE tbl=? AND row_id=?', (table, row_id))
            rule = RULES.get(table)
            if rule is None or table not in tables:
                continue
            entry = self._capture_row(conn, rule, row_id, single)
            if entry:
                out.append(entry)
        return out

    def _capture_row(self, conn, rule: Rule, row_id: str, single: bool) -> dict[str, Any] | None:
        table = rule.table
        row = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
        state = self._state(conn, table, row_id)
        if row is None:
            if table == 'sessions' and 'session_messages' in self._tables(conn):
                conn.execute('DELETE FROM session_messages WHERE session_id=?', (row_id,))
            if state['new'] or state['deleted']:
                return None
            stamp = self.tick(conn)
            state['deleted'] = stamp
            self._save_state(conn, table, row_id, state)
            return self._append(conn, table, row_id, stamp, {'del': True})
        if not self._syncs(rule, row, single, conn):
            if rule.table == 'credentials' and not state['new'] and self._ours(rule, row, single):
                # It went out before and is now kept here only: it stops
                # being the shared row, so deleting it here later deletes
                # nothing elsewhere.
                conn.execute('DELETE FROM syncstate WHERE tbl=? AND row_id=?', (table, row_id))
            return None
        if table == 'tasks' and 'callback_binding' in row.keys() and row['callback_url'] and row['callback_key_id']:
            from cognitrix.devices.callbacks import bind_callback
            row = bind_callback(conn, row)
        body: dict[str, Any] = {}
        stamp = ''
        fields = state['fields']
        missing = [c for c in rule.device_defaults if c in row.keys() and not row[c] and state['new']]
        if missing:
            sets = ', '.join(f'{_q(c)} = ?' for c in missing)
            conn.execute(f'UPDATE {_q(table)} SET {sets} WHERE id=?', [self.me] * len(missing) + [row_id])
            row = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
        kind = row['kind'] if 'kind' in row.keys() else None
        skip = rule.skipped_columns(kind)
        values: dict[str, Any] = {}
        digests: dict[str, str] = {}
        for col in row.keys():
            if col in skip:
                continue
            if col in rule.sealed:
                # Sealed afresh each time it goes: its plain value tells
                # whether it changed, and it is sealed only if it did.
                try:
                    digests[col] = self.keyring.stored_digest(row[col])
                except sealed.LocalUnreadable:
                    # This install can't open its own copy: say nothing about
                    # it rather than send it as empty over the others' good ones.
                    continue
                values[col] = _SEALED
                continue
            values[col] = self._outgoing(conn, rule, col, row, materialize_chat=True)
            digests[col] = vhash(values[col])
        changed = {col for col, digest in digests.items() if not fields.get(col) or fields[col][0] != digest}
        for group in rule.atomic:
            if changed.intersection(group):
                changed.update(group)
        if table == 'task_triggers' and changed.intersection({'source_id', 'cursor'}):
            # A live change can arrive before the row. Identify portable trigger
            # sources even when the receiver has no prior snapshot of the kind.
            changed.add('kind')
        for column, value in values.items():
            if column not in changed:
                continue
            if value is _SEALED:
                value = self.keyring.outgoing(row[column])
            digest = digests[column]
            prev = fields.get(column)
            stamp = stamp or self.tick(conn)
            size, tail = None, ''
            change: dict[str, Any] = {'v': value}
            if column in rule.lists:
                items = parse_list(value)
                if items is not None:
                    size, tail = len(items), (ihash(items[-1]) if items else '')
                    base = prev[3] if prev and len(prev) > 4 else None
                    known = prev[6] if prev and len(prev) > 6 else ''
                    replaced = prev[7] if prev and len(prev) > 7 else ''
                    if base is not None and base <= len(items) and (
                            vhash(items[:base]) == known if known
                            else base == 0 or ihash(items[base - 1]) == prev[4]):
                        # Only added to the end of what the others have.
                        change = {'a': items[base:], 'n': base, 'k': prev[4]}
                        keys = tail_keys(base, prev[5] if len(prev) > 5 else [])
                        keys += [item_key(stamp, i) for i in range(len(items) - base)]
                    elif base is None:
                        # First time out: merges with what the others may
                        # already have (a device rejoining, say).
                        keys = [item_key(stamp, i) for i in range(len(items))]
                        change = {'v': value, 'q': keys}
                    else:
                        # Cleared, rewound, edited or compacted: a replacement.
                        keys = [item_key(stamp, i) for i in range(len(items))]
                        replaced = stamp
                        change = {'v': value, 'q': keys, 'rs': stamp}
                    body[column] = change
                    fields[column] = [digest, stamp, self.me, size, tail, keys, vhash(items), replaced]
                    continue
            body[column] = change
            fields[column] = [digest, stamp, self.me, size, tail]
        if not body:
            return None
        if state['new'] or state['deleted']:
            self._dirty_children(conn, table, row_id)
        state['deleted'] = ''
        self._save_state(conn, table, row_id, state)
        return self._append(conn, table, row_id, stamp, body)

    def _dirty_children(self, conn, table: str, row_id: str) -> None:
        """A row becoming syncable: rows that belong to it (a chat's pictures,
        a task's deliverables, a page's versions/comments/data) go next."""
        tables = self._tables(conn)
        for child in RULES.values():
            if child.table not in tables:
                continue
            cols = self.columns(conn, child.table)
            for parent_table, fk_col in child.all_parents():
                if parent_table == table and fk_col in cols:
                    conn.execute(
                        f'INSERT OR IGNORE INTO syncdirty (tbl, row_id) SELECT ?, id FROM {_q(child.table)} '
                        f'WHERE {_q(fk_col)} = ?',
                        (child.table, row_id),
                    )

    def detach(self, table: str, row_id: str) -> None:
        """A row that went out before is now kept on this device only (a saved
        sign-in marked so): it stops being the shared row here. Deleting it
        later deletes nothing elsewhere; sharing it again later sends it whole,
        newer than anything the others did to their copy meanwhile."""
        conn = self._conn()
        try:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM syncstate WHERE tbl=? AND row_id=?', (table, row_id))
            conn.execute('DELETE FROM syncdirty WHERE tbl=? AND row_id=?', (table, row_id))
            conn.execute('DELETE FROM syncneeds WHERE tbl=? AND row_id=?', (table, row_id))
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()

    def full_entry(self, table: str, row_id: str, column: str) -> dict[str, Any] | None:
        """A whole-value entry for one column, when another device couldn't
        apply an append (it was missing the start). Keeps the column's own
        stamp, so it doesn't beat newer edits elsewhere."""
        rule = RULES.get(table)
        if rule is None:
            return None
        conn = self._conn()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
            kind = row['kind'] if row is not None and 'kind' in row.keys() else None
            skip = rule.skipped_columns(kind)
            if row is None or column not in row.keys() or column in skip \
                    or not self._syncs(rule, row, self._single_person(conn), conn):
                conn.execute('COMMIT')
                return None
            state = self._state(conn, table, row_id)
            prev = state['fields'].get(column) or []
            if column in rule.device_defaults and (
                    not row[column] or row[column] == UNKNOWN_DEVICE or (len(prev) > 1 and prev[1] == '0')):
                conn.execute('COMMIT')
                return None  # an inferred default cannot override an authoritative binding
            stamp = prev[1] if len(prev) > 1 and prev[1] and prev[1] != '0' else self.tick(conn)
            try:
                change: dict[str, Any] = {'v': self._outgoing(conn, rule, column, row, materialize_chat=True)}
            except sealed.LocalUnreadable:
                conn.execute('COMMIT')
                return None
            if column in rule.lists and len(prev) > 5 and prev[5]:
                change['q'] = prev[5]
                if len(prev) > 7 and prev[7]:
                    change['rs'] = prev[7]
            body = {column: change}
            if table == 'task_triggers' and column in ('source_id', 'cursor') and 'kind' in row.keys():
                body['kind'] = {'v': row['kind']}
            elif table == 'tasks' and column in LAST_RUN:
                for col in LAST_RUN:
                    if col in row.keys() and col not in body:
                        body[col] = {'v': self._outgoing(conn, rule, col, row, materialize_chat=True)}
            entry = self._append(conn, table, row_id, stamp, body)
            conn.execute('COMMIT')
            return entry
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()

    # -- apply ---------------------------------------------------------------

    def apply(self, entries: Iterable[dict[str, Any]], upto: dict[str, int] | None = None,
              ) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
        """Apply other devices' entries. Returns (entries to pass on: the ones
        that were new here, plus this device's own changes captured first so
        none is overwritten unseen; columns that need a whole value).

        ``upto``: the sender caught this device up: it has sent everything it
        had up to these sequence numbers (the rest was replaced by later
        entries), so ``syncseen`` may move past gaps up to there."""
        entry_list = list(entries)

        def _run() -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
            conn = self._conn()
            fresh: list[dict[str, Any]] = []
            needs: list[tuple[str, str, str]] = []
            try:
                conn.execute('BEGIN IMMEDIATE')
                fresh.extend(self._capture_locked(conn))
                seen = {r[0]: int(r[1]) for r in conn.execute('SELECT origin, seq FROM syncseen')}
                tables = self._tables(conn)
                single = self._single_person(conn)
                touched: set[str] = set()
                for entry in entry_list:
                    if not _valid(entry) or entry['o'] == self.me:
                        continue
                    if entry['s'] <= seen.get(entry['o'], 0) or conn.execute(
                            'SELECT 1 FROM synclog WHERE origin=? AND seq=?', (entry['o'], entry['s'])).fetchone():
                        continue
                    rule = RULES.get(entry['t'])
                    if rule and rule.table in tables:
                        entry = self._without_local(conn, rule, entry)
                    self._observe(conn, entry['h'])
                    self._store(conn, entry)
                    touched.add(entry['o'])
                    fresh.append(entry)
                    if rule is None or entry['t'] not in tables:
                        continue  # kept to pass on; this version doesn't sync that table
                    self._apply_one(conn, rule, entry, single, needs)
                for origin, upto_seq in (upto or {}).items():
                    if origin != self.me and isinstance(upto_seq, int) and upto_seq > seen.get(origin, 0):
                        seen[origin] = upto_seq
                        touched.add(origin)
                for origin in touched:
                    at = seen.get(origin, 0)
                    while conn.execute('SELECT 1 FROM synclog WHERE origin=? AND seq=?', (origin, at + 1)).fetchone():
                        at += 1
                    conn.execute('INSERT OR REPLACE INTO syncseen (origin, seq) VALUES (?, ?)', (origin, at))
                if needs:
                    still_needed = {
                        (r[0], r[1], r[2])
                        for r in conn.execute('SELECT tbl, row_id, col FROM syncneeds')
                    }
                    needs = list(dict.fromkeys(n for n in needs if n in still_needed))
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            finally:
                conn.close()
            return fresh, needs

        return retry_sqlite_locked_sync(_run)

    def agent_id(self, row_id: str) -> str:
        """This database's id for an agent, including merged starter agents."""
        conn = self._conn()
        try:
            return self._alias(conn, 'agents', row_id)
        finally:
            conn.close()

    def _alias(self, conn, table: str, row_id: str) -> str:
        for _ in range(8):
            row = conn.execute('SELECT new_id FROM syncalias WHERE tbl=? AND old_id=?', (table, row_id)).fetchone()
            if not row:
                break
            row_id = row[0]
        return row_id

    def _apply_one(self, conn, rule: Rule, entry: dict[str, Any], single: bool,
                   needs: list[tuple[str, str, str]]) -> None:
        table, stamp, body = rule.table, entry['h'], entry['b']
        row_id = self._alias(conn, table, entry['r'])
        if table == 'tasks':
            archived = conn.execute('SELECT owner_id FROM device_task_history WHERE id=?', (row_id,)).fetchone()
            if archived and archived[0] != self.owner:
                return  # another local person's immutable run history still owns this id
        state = self._state(conn, table, row_id)
        fields = state['fields']
        row = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
        if row is not None and not self._writable(rule, row, single, fields, conn):
            return  # someone else's row on this install: never touched from a device group
        if 'del' in body:
            if state['deleted'] and state['deleted'] >= stamp:
                return
            if any(len(f) > 1 and f[1] > stamp for f in fields.values()):
                return  # edited here after that delete
            if table == 'tasks' and row is not None:
                deleted_at = conn.execute("SELECT datetime('now')").fetchone()[0]
                local_deleted_at = receive_tombstone(conn, row_id, deleted_at)
                conn.execute('UPDATE tasks SET deleted_at = ?, schedule_enabled = 0, next_run_at = NULL, '
                             'wake_pending = 0, autostart = 0 WHERE id = ?', (local_deleted_at, row_id))
            else:
                if row is not None and rule.copies:
                    self.dropped.append((table, dict(row)))  # its files here go too
                conn.execute(f'DELETE FROM {_q(table)} WHERE id=?', (row_id,))
                if table == 'sessions' and 'session_messages' in self._tables(conn):
                    conn.execute('DELETE FROM session_messages WHERE session_id=?', (row_id,))
            state['deleted'] = stamp
            self._save_state(conn, table, row_id, state)
            return
        if state['deleted'] and state['deleted'] >= stamp:
            return
        if row is None and any(isinstance(body.get(c), dict) and body[c].get('v') for c in rule.skip_if):
            return  # kept on its own device (an older version sent it)
        columns = self.columns(conn, table)
        kind = row['kind'] if row is not None and 'kind' in row.keys() else None
        incoming_kind = body.get('kind')
        if isinstance(incoming_kind, dict):
            kind = incoming_kind.get('v', kind)
        skip = rule.skipped_columns(kind)
        # Deleted here, but another device changed it later: the change wins
        # and the row comes back. The entry holds only what changed, so every
        # other column is asked for whole (each keeps its own older stamp).
        revive = row is None and bool(state['deleted'])
        if revive:
            fields.clear()
            state['deleted'] = ''
            for column in columns:
                if column in skip or column in body:
                    continue
                needs.append((table, row_id, column))
                conn.execute('INSERT OR IGNORE INTO syncneeds (tbl, row_id, col) VALUES (?, ?, ?)',
                             (table, row_id, column))
        if row is None and not revive:
            for parent_table, fk_col in rule.all_parents():
                fk_change = body.get(fk_col)
                fk_val = fk_change.get('v') if isinstance(fk_change, dict) else None
                if fk_val and parent_table in self._tables(conn):
                    parent_rule = RULES.get(parent_table)
                    parent = conn.execute(f'SELECT * FROM {_q(parent_table)} WHERE id=?', (fk_val,)).fetchone()
                    if parent is not None and parent_rule is not None and not self._syncs(parent_rule, parent, single, conn):
                        return  # parent belongs to another person or is kept local on this install
                    break
            other = self._same_thing(conn, rule, row_id, body, single, entry['o'])
            if other:
                keep = min(other, row_id)
                if keep == other:
                    conn.execute('INSERT OR REPLACE INTO syncalias (tbl, old_id, new_id) VALUES (?, ?, ?)',
                                 (table, row_id, other))
                    if table == 'agents':
                        # Chats or teams that arrived first point at the
                        # other device's id: point them here.
                        self._repoint(conn, row_id, other)
                    row_id = other
                else:
                    self._rename(conn, table, other, row_id)
                state = self._state(conn, table, row_id)
                fields = state['fields']
                row = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
        changes: dict[str, Any] = {}
        last_run_wins: bool | None = None
        if table == 'tasks':
            incoming_lr = _entry_last_run_key(body, stamp)
            if incoming_lr is not None:
                existing_lr_at = (
                    row['last_run_at']
                    if row is not None and 'last_run_at' in row.keys()
                    else None
                )
                existing_lr_hlc = max(
                    (str(fields[c][1] or '') for c in LAST_RUN if c in fields and len(fields[c]) > 1),
                    default='',
                )
                last_run_wins = incoming_lr > _last_run_key(existing_lr_at, existing_lr_hlc)
        for column, change in body.items():
            if column not in columns or column in skip or not isinstance(change, dict):
                continue
            prev = fields.get(column) or []
            prev_stamp = prev[1] if len(prev) > 1 else ''
            if column in rule.lists:
                current_val = row[column] if row is not None else None
                if table == 'sessions' and column == 'chat' and row is not None:
                    current_val = self._session_chat_value(conn, row_id, current_val)
                merged = self._merge_list(current_val, change, prev, entry)
                if merged is NEED:
                    needs.append((table, row_id, column))
                    conn.execute('INSERT OR IGNORE INTO syncneeds (tbl, row_id, col) VALUES (?, ?, ?)',
                                 (table, row_id, column))
                    continue
                if 'v' in change:
                    conn.execute('DELETE FROM syncneeds WHERE tbl=? AND row_id=? AND col=?', (table, row_id, column))
                if merged is None:
                    continue
                value, items, keys, moved, replaced = merged
                if not moved:
                    if row is None or current_val is None:
                        changes[column] = value  # a new row (or NULL list column) still gets its (empty) list
                    elif table == 'sessions' and column == 'chat':
                        # Even when sessions.chat was already '[]' (pre-pairing local storage),
                        # keep local session_messages aligned with the merged list.
                        self._sync_session_messages(conn, row_id, items)
                    if prev:
                        fields[column] = [*(list(prev[:5]) + [None] * 5)[:5], keys, vhash(items), replaced]
                    elif replaced:
                        # A clear that reached an empty (or missing) chat
                        # first: nothing to change, but it must still win
                        # over the messages it cleared when they arrive.
                        fields[column] = [vhash(value), stamp, entry['o'], len(items),
                                          ihash(items[-1]) if items else '', keys, vhash(items), replaced]
                    continue
                fields[column] = [vhash(value), max(stamp, prev_stamp), entry['o'], len(items),
                                  ihash(items[-1]) if items else '', keys, vhash(items), replaced]
                changes[column] = value
                continue
            if 'v' not in change:
                continue
            if column in rule.sealed:
                if prev_stamp >= stamp:
                    self._need_met(conn, table, row_id, column, prev_stamp)
                    continue
                try:
                    value = self.keyring.incoming(change['v'])
                    digest = self.keyring.wire_digest(change['v'])
                except sealed.Unreadable:
                    # Sealed with a group key this device hasn't heard of
                    # yet: ask for it whole again (sealed with a key both
                    # have by then), and for nothing older than this.
                    needs.append((table, row_id, column))
                    conn.execute('INSERT INTO syncneeds (tbl, row_id, col, at) VALUES (?, ?, ?, ?) '
                                 'ON CONFLICT (tbl, row_id, col) DO UPDATE SET at = MAX(at, excluded.at)',
                                 (table, row_id, column, stamp))
                    continue
                self._need_met(conn, table, row_id, column, stamp)
                fields[column] = [digest, stamp, entry['o'], None, '']
                changes[column] = value
                continue
            conn.execute('DELETE FROM syncneeds WHERE tbl=? AND row_id=? AND col=?', (table, row_id, column))
            if table == 'tasks' and column in LAST_RUN:
                if not last_run_wins:
                    continue
            elif prev_stamp >= stamp:
                continue
            value = self._incoming(rule, column, change['v'], single, entry['o'])
            if value is SKIP:
                continue
            if (
                table == 'sessions'
                and column == 'updated_at'
                and (value is None or (isinstance(value, str) and not value.strip()))
                and row is not None
                and row['updated_at']
            ):
                continue
            value = self._agent_ref(conn, column, value)
            fields[column] = [vhash(change['v']), stamp, entry['o'], None, '']
            if table == 'tasks' and column == 'deleted_at':
                value = receive_tombstone(conn, row_id, value)
            changes[column] = value
        if 'created_at' in body and rule.owner in body and ('title' in body or 'task_id' in body):
            for column in rule.device_defaults:
                if column in columns and column not in body and (row is None or row[column] in (None, '', UNKNOWN_DEVICE)):
                    origin = self._field_origin([None, stamp, entry['o']])
                    changes[column] = origin
                    fields[column] = [vhash(origin), '0', '', None, '']
        if changes:
            all_parents = rule.all_parents()
            if all_parents:
                tables_now = self._tables(conn)
                has_any_parent_val = False
                for parent_table, fk_col in all_parents:
                    if fk_col in changes:
                        fk_val = changes.get(fk_col)
                    elif row is not None and fk_col in row.keys():
                        fk_val = row[fk_col]
                    else:
                        fk_val = None
                    if fk_val:
                        has_any_parent_val = True
                        if parent_table in tables_now:
                            parent_rule = RULES.get(parent_table)
                            parent = conn.execute(
                                f'SELECT * FROM {_q(parent_table)} WHERE id=?', (fk_val,),
                            ).fetchone()
                            if parent is not None and parent_rule is not None \
                                    and not self._syncs(parent_rule, parent, single, conn):
                                return  # target parent belongs to another person or is kept local
                        break
                if row is None and not revive and not rule.allow_orphan and not has_any_parent_val:
                    # Reject explicit all-empty parent FK inserts when orphans are disallowed.
                    if all(fk_col in body for _pt, fk_col in all_parents):
                        return
            if row is None:
                if rule.optional_owner and rule.optional_owner in body and rule.optional_owner not in changes:
                    return  # rejected non-owner principal for optional_owner column
                if rule.owner and rule.owner in columns and rule.owner not in changes:
                    # A new row is always the group owner's here.
                    changes[rule.owner] = self.owner
                if not revive:
                    # The first entry seen for this row holds only what last
                    # changed (older entries were replaced by a delete that
                    # lost): ask for the rest whole.
                    for column in columns:
                        if column in skip or column in body or column == rule.owner:
                            continue
                        needs.append((table, row_id, column))
                        conn.execute('INSERT OR IGNORE INTO syncneeds (tbl, row_id, col) VALUES (?, ?, ?)',
                                     (table, row_id, column))
                for column in rule.device_defaults:
                    if column in columns and not changes.get(column):
                        # A delta overtook the initial snapshot. Do not run an
                        # unclassified task or open a local trigger source.
                        changes[column] = UNKNOWN_DEVICE
                        fields[column] = [vhash(UNKNOWN_DEVICE), '0', '', None, '']
                if table == 'tasks' and 'status' in columns:
                    # Local lifecycle cache; raw SQLite inserts bypass model defaults.
                    synced_status = changes.get('last_run_status')
                    changes['status'] = (
                        synced_status if synced_status in ('completed', 'failed', 'cancelled') else 'pending'
                    )
                names = ['id', *changes]
                marks = ', '.join('?' for _ in names)
                conn.execute(f'INSERT INTO {_q(table)} ({", ".join(_q(n) for n in names)}) VALUES ({marks})',
                             [row_id, *changes.values()])
                self._dirty_children(conn, table, row_id)
            else:
                if table == 'tasks' and any(col in changes for col in LAST_RUN) and 'status' in columns:
                    synced_status = changes.get('last_run_status')
                    if synced_status in ('completed', 'failed', 'cancelled') and row['status'] != 'in_progress':
                        changes['status'] = synced_status
                if rule.refresh and any(c in changes and c in row.keys() and changes[c] != row[c]
                                        for c in rule.refresh[0]):
                    # Made again elsewhere: this device's copy is out of date.
                    # Mark as refresh (not delete) so drop_copies keeps reference-level offline pins.
                    refreshed = dict(row)
                    refreshed['_sync_refresh'] = True
                    self.dropped.append((table, refreshed))
                    for column, reset in rule.refresh[1]:
                        if column in columns:
                            changes[column] = reset
                if changes:
                    sets = ', '.join(f'{_q(c)} = ?' for c in changes)
                    conn.execute(f'UPDATE {_q(table)} SET {sets} WHERE id=?', [*changes.values(), row_id])
            if table == 'sessions' and 'chat' in changes:
                self._sync_session_messages(conn, row_id, parse_list(changes['chat']) or [])
        # Columns this device has that the entry didn't name: remember them as
        # known and oldest, so they don't go out as fresh edits.
        current = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
        if current is not None:
            for column in current.keys():
                if column in skip or column in fields:
                    continue
                if column in rule.sealed:
                    try:
                        fields[column] = [self.keyring.stored_digest(current[column]), '0', '', None, '']
                    except sealed.LocalUnreadable:
                        pass
                    continue
                value = self._outgoing(conn, rule, column, current, materialize_chat=True)
                items = parse_list(value) if column in rule.lists else None
                if items is not None:
                    fields[column] = [vhash(value), '0', '', len(items), ihash(items[-1]) if items else '',
                                      [], vhash(items), '']
                else:
                    fields[column] = [vhash(value), '0', '', None, '']
            state['deleted'] = ''
        self._save_state(conn, table, row_id, state)

    def _need_met(self, conn, table: str, row_id: str, column: str, stamp: str) -> None:
        """A whole value at ``stamp`` is here now: a wait for one that old or
        older is over (a newer one is still waited for)."""
        conn.execute('DELETE FROM syncneeds WHERE tbl=? AND row_id=? AND col=? AND at <= ?',
                     (table, row_id, column, stamp))

    def _merge_list(self, current: Any, change: dict[str, Any], prev: list, entry: dict[str, Any]):
        """Merge another device's list change (a chat's messages) into this
        device's list.

        Every item carries an order key: the clock stamp of the change that
        added it, then its place in that change. Items both sides added since
        they last agreed are all kept, sorted by key, so every device ends with
        the same order whichever way the changes reached it (the same message
        on both sides counts once). A replacement (a chat cleared, rewound or
        compacted) is a whole list with its stamp: the latest replacement
        wins, together with items appended anywhere after it.

        Returns NEED, None, or (value, items, keys, moved, replaced stamp)."""
        prev_stamp = prev[1] if len(prev) > 1 else ''
        here_r = str(prev[7]) if len(prev) > 7 and prev[7] else ''
        here = parse_list(current)
        if here is None:
            here = []
        here_k = tail_keys(len(here), prev[5] if len(prev) > 5 else [])
        there_r = ''
        if 'a' in change:
            base = int(change.get('n') or 0)
            if base and (len(here) < base or ihash(here[base - 1]) != change.get('k')):
                return NEED
            items = change.get('a')
            items = items if isinstance(items, list) else []
            there = here[:base] + items
            there_k = here_k[:base] + [item_key(entry['h'], i) for i in range(len(items))]
        else:
            there = parse_list(change.get('v'))
            if there is None:
                if prev_stamp >= entry['h']:
                    return None
                return change.get('v'), [], [], True, here_r
            there_k = tail_keys(len(there), change.get('q'))
            there_r = str(change.get('rs') or '')
        if there_r != here_r and (there_r or here_r):
            # One side replaced the list after the other's last replacement.
            if there_r > here_r:
                base_items, base_k, other, other_k, stamp = there, there_k, here, here_k, there_r
            else:
                base_items, base_k, other, other_k, stamp = here, here_k, there, there_k, here_r
            low = [(x, k) for x, k in zip(base_items, base_k, strict=False) if not _later(k, stamp)]
            high = _union([(x, k) for x, k in zip(base_items, base_k, strict=False) if _later(k, stamp)],
                          [(x, k) for x, k in zip(other, other_k, strict=False) if _later(k, stamp)])
            merged_pairs = low + high
            merged = [x for x, _ in merged_pairs]
            keys = [k for _, k in merged_pairs]
            moved = [ihash(x) for x in merged] != [ihash(x) for x in here]
            return json.dumps(merged, ensure_ascii=False), merged, keys, moved, stamp
        common = 0
        for a, b in zip(here, there, strict=False):
            if ihash(a) != ihash(b):
                break
            common += 1
        prefix_k = [min(k for k in (h, t) if k) if (h or t) else ''
                    for h, t in zip(here_k[:common], there_k[:common], strict=False)]
        tail = _union(list(zip(here[common:], here_k[common:], strict=False)),
                      list(zip(there[common:], there_k[common:], strict=False)))
        merged = here[:common] + [x for x, _ in tail]
        keys = prefix_k + [k for _, k in tail]
        moved = [ihash(x) for x in merged] != [ihash(x) for x in here]
        return json.dumps(merged, ensure_ascii=False), merged, keys, moved, here_r

    def _same_thing(self, conn, rule: Rule, row_id: str, body: dict[str, Any], single: bool, origin: str = '') -> str:
        """A row here that the incoming new row is really the same as."""
        table = rule.table
        if rule.singleton and rule.owner:
            row = conn.execute(f'SELECT id FROM {_q(table)} WHERE {_q(rule.owner)} = ? AND id != ? ORDER BY id LIMIT 1',
                               (self.owner, row_id)).fetchone()
            return row[0] if row else ''
        values = {c: ch['v'] for c, ch in body.items() if isinstance(ch, dict) and 'v' in ch}
        if rule.match_key is not None:
            wanted = rule.match_key(values)
            if not wanted:
                return ''
            for row in conn.execute(f'SELECT * FROM {_q(table)} WHERE id != ? ORDER BY id', (row_id,)):
                if self._syncs(rule, row, single) and rule.match_key(dict(row)) == wanted:
                    return row['id']
            return ''
        if rule.match:
            if any(c not in values for c in rule.match):
                return ''
            params: list[Any] = []
            for c in rule.match:
                val = self._incoming(rule, c, values[c], single, origin)
                if val is SKIP:
                    return ''
                params.append(val)
            where = ' AND '.join(f'{_q(c)} IS ?' for c in rule.match)
            for row in conn.execute(f'SELECT * FROM {_q(table)} WHERE {where} AND id != ? ORDER BY id',
                                    [*params, row_id]):
                if self._syncs(rule, row, single):
                    return row['id']
        return ''

    def _rename(self, conn, table: str, old: str, new: str) -> None:
        """Give a row here the id the other devices use. For an agent, point
        the columns that hold agent ids at it too, in every table on this
        device (tasks and other local ones included); free text is left be."""
        conn.execute(f'UPDATE {_q(table)} SET id=? WHERE id=?', (new, old))
        if table == 'agents':
            self._repoint(conn, old, new)
        state = self._state(conn, table, old)
        conn.execute('DELETE FROM syncstate WHERE tbl=? AND row_id=?', (table, old))
        if not state['new']:
            self._save_state(conn, table, new, state)
        conn.execute('INSERT OR REPLACE INTO syncalias (tbl, old_id, new_id) VALUES (?, ?, ?)', (table, old, new))
        conn.execute('DELETE FROM syncdirty WHERE tbl=? AND row_id=?', (table, old))

    def _agent_ref(self, conn, column: str, value: Any) -> Any:
        """An agent id (or JSON list of them) from another device, through
        the ids this device merged into one."""
        if column in AGENT_REF_COLUMNS and isinstance(value, str) and value:
            return self._alias(conn, 'agents', value)
        if column in AGENT_PREFIXED_COLUMNS and isinstance(value, str) and value.startswith(AGENT_PREFIX):
            aid = value[len(AGENT_PREFIX):]
            if aid:
                return AGENT_PREFIX + self._alias(conn, 'agents', aid)
        if column in AGENT_REF_LISTS and isinstance(value, str) and value.startswith('['):
            for old, new in conn.execute('SELECT old_id, new_id FROM syncalias WHERE tbl=?', ('agents',)).fetchall():
                value = rewrite_ref_list(value, old, self._alias(conn, 'agents', new))
        return value

    def _repoint(self, conn, old: str, new: str) -> None:
        """Point every column that holds an agent id at ``new`` instead of
        ``old``, in every table on this device (tasks, queued runs and other
        local ones included); free text is left be."""
        for other in self._tables(conn):
            if other.startswith('sync') or other == 'sqlite_sequence':
                continue
            for column in self.columns(conn, other):
                if column in AGENT_REF_COLUMNS:
                    conn.execute(f'UPDATE {_q(other)} SET {_q(column)} = ? WHERE {_q(column)} = ?', (new, old))
                elif column in AGENT_PREFIXED_COLUMNS:
                    conn.execute(
                        f'UPDATE {_q(other)} SET {_q(column)} = ? WHERE {_q(column)} = ?',
                        (f'{AGENT_PREFIX}{new}', f'{AGENT_PREFIX}{old}'),
                    )
                elif column in AGENT_REF_LISTS:
                    for ref in conn.execute(f'SELECT rowid, {_q(column)} FROM {_q(other)} '
                                            f'WHERE typeof({_q(column)}) = \'text\' AND instr({_q(column)}, ?) > 0',
                                            (old,)).fetchall():
                        value = rewrite_ref_list(ref[1], old, new)
                        if value != ref[1]:
                            conn.execute(f'UPDATE {_q(other)} SET {_q(column)} = ? WHERE rowid = ?',
                                         (value, ref[0]))

    # -- devices -------------------------------------------------------------

    def departure(self, removed_at: str) -> dict[str, Any] | None:
        """Journal this device's removal, reusing it if an earlier Leave was interrupted."""
        with closing(self._conn()) as conn:
            old = conn.execute(f'SELECT removed_at FROM {DEVICES_TABLE} WHERE id=? AND removed_by=?',
                               (self.me, self.me)).fetchone()
            if old and old[0]:
                rows = conn.execute('SELECT origin, seq, hlc, tbl, row_id, body FROM synclog '
                                    'WHERE origin=? AND tbl=? AND row_id=? ORDER BY seq DESC',
                                    (self.me, DEVICES_TABLE, self.me))
                for row in rows:
                    entry = _entry(row)
                    if entry['b'].get('removed_at', {}).get('v') == old[0]:
                        return entry
        self.put_device(self.me, removed_at=removed_at, removed_by=self.me)
        return (self.capture_row(DEVICES_TABLE, self.me)
                or self.full_entry(DEVICES_TABLE, self.me, 'removed_at'))

    def devices(self) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            if DEVICES_TABLE not in self._tables(conn):
                return []
            out = []
            for r in conn.execute(f'SELECT * FROM {DEVICES_TABLE} ORDER BY added_at, id'):
                item = dict(r)
                try:
                    item['addresses'] = json.loads(item.get('addresses') or '[]')
                except ValueError:
                    item['addresses'] = []
                out.append(item)
            return out
        finally:
            conn.close()

    def put_device(self, device_id: str, **values: Any) -> None:
        """Add or change a row in the group's devices list (it syncs)."""
        if 'addresses' in values and not isinstance(values['addresses'], str):
            values['addresses'] = json.dumps(list(values['addresses'] or []))
        conn = self._conn()
        try:
            now = time.strftime('%Y-%m-%d %H:%M:%S')
            exists = conn.execute(f'SELECT id FROM {DEVICES_TABLE} WHERE id=?', (device_id,)).fetchone()
            values['updated_at'] = now
            if exists:
                sets = ', '.join(f'{_q(k)} = ?' for k in values)
                conn.execute(f'UPDATE {DEVICES_TABLE} SET {sets} WHERE id=?', [*values.values(), device_id])
            else:
                values.setdefault('created_at', now)
                names = ['id', *values]
                conn.execute(f'INSERT INTO {DEVICES_TABLE} ({", ".join(_q(n) for n in names)}) '
                             f'VALUES ({", ".join("?" for _ in names)})', [device_id, *values.values()])
        finally:
            conn.close()

    def stats(self) -> dict[str, int]:
        conn = self._conn()
        try:
            return {'log': conn.execute('SELECT COUNT(*) FROM synclog').fetchone()[0],
                    'dirty': conn.execute('SELECT COUNT(*) FROM syncdirty').fetchone()[0],
                    'seq': int(self._meta(conn, 'seq', '0') or 0)}
        finally:
            conn.close()


def _entry(row) -> dict[str, Any]:
    try:
        body = json.loads(row[5])
    except ValueError:
        body = {}
    return {'o': row[0], 's': int(row[1]), 'h': row[2], 't': row[3], 'r': row[4], 'b': body}


def _valid(entry: Any) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get('o'), str) and isinstance(entry.get('s'), int)
            and isinstance(entry.get('h'), str) and isinstance(entry.get('t'), str)
            and isinstance(entry.get('r'), str) and entry['r'] and isinstance(entry.get('b'), dict))
