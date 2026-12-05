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
- list columns: items appended on two devices are both kept, in an order
  every device works out the same way; a rewritten list (a compacted chat)
  falls back to the later stamp;
- deletes win over older edits, never over newer ones.

Every entry a device has seen is kept in ``synclog`` so it can pass it on:
a device that only meets the VPS still gets the laptop's changes through it.
An entry is dropped once a newer one for the same row replaces all of it.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterable
from typing import Any

from cognitrix.devices.tables import DEVICES_TABLE, RULES, SKIP_ALWAYS, Rule

ME = '@me'
NEED = object()

SCHEMA = (
    'CREATE TABLE IF NOT EXISTS syncmeta (key TEXT PRIMARY KEY, value TEXT)',
    'CREATE TABLE IF NOT EXISTS syncdirty (tbl TEXT NOT NULL, row_id TEXT NOT NULL, PRIMARY KEY (tbl, row_id))',
    'CREATE TABLE IF NOT EXISTS syncstate (tbl TEXT NOT NULL, row_id TEXT NOT NULL, fields TEXT, '
    'deleted TEXT, PRIMARY KEY (tbl, row_id))',
    'CREATE TABLE IF NOT EXISTS synclog (origin TEXT NOT NULL, seq INTEGER NOT NULL, hlc TEXT NOT NULL, '
    'tbl TEXT NOT NULL, row_id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY (origin, seq))',
    'CREATE INDEX IF NOT EXISTS synclog_row ON synclog (tbl, row_id)',
    'CREATE TABLE IF NOT EXISTS syncseen (origin TEXT PRIMARY KEY, seq INTEGER NOT NULL)',
    'CREATE TABLE IF NOT EXISTS syncneeds (tbl TEXT NOT NULL, row_id TEXT NOT NULL, col TEXT NOT NULL, '
    'PRIMARY KEY (tbl, row_id, col))',
    'CREATE TABLE IF NOT EXISTS syncalias (tbl TEXT NOT NULL, old_id TEXT NOT NULL, new_id TEXT NOT NULL, '
    'PRIMARY KEY (tbl, old_id))',
    f'CREATE TABLE IF NOT EXISTS {DEVICES_TABLE} (id TEXT PRIMARY KEY, name TEXT, public_key TEXT, '
    'platform TEXT, version TEXT, addresses TEXT, added_at TEXT, added_by TEXT, removed_at TEXT, '
    'removed_by TEXT, created_at TEXT, updated_at TEXT)',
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


KEEP_KEYS = 500  # order keys kept for the newest items of a list column


def item_key(stamp: str, index: int) -> str:
    """Where an appended item sorts among items other devices added at the
    same time: the change's clock, then its place in that change."""
    return f'{stamp}{index:05d}'


def tail_keys(count: int, keys: Any) -> list[str]:
    """Order keys lined up with a list's items (older items without one get '')."""
    keys = [str(k) for k in keys] if isinstance(keys, list) else []
    keys = keys[-count:] if count else []
    return [''] * (count - len(keys)) + keys


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


class Engine:
    """Sync bookkeeping for one database file. Thread-safe per call (each call
    opens its own connection); callers serialise calls that write."""

    def __init__(self, db_path: str, device_id: str, owner: str):
        self.db_path = str(db_path)
        self.me = str(device_id)
        self.owner = str(owner)
        self._columns: dict[str, list[str]] = {}
        self._last_ms = 0
        self._counter = 0

    # -- plumbing ----------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=30000')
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
            for statement in SCHEMA:
                conn.execute(statement)
            tables = self._tables(conn)
            for table in RULES:
                if table in tables:
                    self._triggers(conn, table)
        finally:
            conn.close()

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

    def drop_owned(self) -> int:
        """Start fresh: delete this person's rows in the synced tables (not the
        devices list), before joining a group."""
        conn = self._conn()
        removed = 0
        try:
            conn.execute('BEGIN IMMEDIATE')
            tables = self._tables(conn)
            single = self._single_person(conn)
            for table, rule in RULES.items():
                if table == DEVICES_TABLE or table not in tables or not rule.owner:
                    continue
                cond = f'{_q(rule.owner)} = ?'
                if rule.ownerless and single:
                    cond = f"({cond} OR {_q(rule.owner)} IS NULL OR {_q(rule.owner)} = '')"
                cur = conn.execute(f'DELETE FROM {_q(table)} WHERE {cond}', (self.owner,))
                removed += cur.rowcount or 0
            conn.execute('DELETE FROM syncdirty')
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()
        return removed

    def teardown(self) -> None:
        """Leave the group: stop noticing changes and forget all sync
        bookkeeping. The data itself stays."""
        conn = self._conn()
        try:
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND "
                                        "(name LIKE 'sync_ins_%' OR name LIKE 'sync_upd_%' OR name LIKE 'sync_del_%')"
                                        ).fetchall():
                conn.execute(f'DROP TRIGGER IF EXISTS {_q(name)}')
            tables = self._tables(conn)
            for table in ('syncmeta', 'syncdirty', 'syncstate', 'synclog', 'syncseen', 'syncneeds', 'syncalias',
                          DEVICES_TABLE):
                if table in tables:
                    conn.execute(f'DELETE FROM {table}')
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
        if not rule.owner:
            return True
        try:
            value = row[rule.owner]
        except (IndexError, KeyError):
            return False
        if value == self.owner:
            return True
        return bool(rule.ownerless and single and not value)

    def _outgoing(self, rule: Rule, column: str, value: Any) -> Any:
        if column == rule.owner and value == self.owner:
            return ME
        return value

    def _incoming(self, rule: Rule, column: str, value: Any) -> Any:
        if column == rule.owner and value == ME:
            return self.owner
        return value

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

    def _prune(self, conn, entry: dict[str, Any]) -> None:
        """Drop older entries for the same row that this one fully replaces."""
        body = entry['b']
        whole = 'del' in body
        replaced = {c for c, f in body.items() if isinstance(f, dict) and 'v' in f}
        if not whole and not replaced:
            return
        rows = conn.execute('SELECT origin, seq, hlc, body FROM synclog WHERE tbl=? AND row_id=? AND hlc < ?',
                            (entry['t'], entry['r'], entry['h'])).fetchall()
        for row in rows:
            if (row[0], row[1]) == (entry['o'], entry['s']):
                continue
            try:
                old = json.loads(row[3])
            except ValueError:
                old = {}
            if whole or (old and 'del' not in old and set(old) <= replaced):
                conn.execute('DELETE FROM synclog WHERE origin=? AND seq=?', (row[0], row[1]))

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
            origins = [r[0] for r in conn.execute('SELECT origin FROM syncseen ORDER BY origin')]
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

    def capture(self, limit: int = 500) -> list[dict[str, Any]]:
        """Turn dirty rows into this device's change entries."""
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
            if state['new'] or state['deleted']:
                return None
            stamp = self.tick(conn)
            state['deleted'] = stamp
            self._save_state(conn, table, row_id, state)
            return self._append(conn, table, row_id, stamp, {'del': True})
        if not self._ours(rule, row, single):
            return None
        body: dict[str, Any] = {}
        stamp = ''
        fields = state['fields']
        for column in row.keys():
            if column in SKIP_ALWAYS or column in rule.local:
                continue
            value = self._outgoing(rule, column, row[column])
            digest = vhash(value)
            prev = fields.get(column)
            if prev and prev[0] == digest:
                continue
            stamp = stamp or self.tick(conn)
            size, tail = None, ''
            change: dict[str, Any] = {'v': value}
            keys: list[str] = []
            if column in rule.lists:
                items = parse_list(value)
                if items is not None:
                    size, tail = len(items), (ihash(items[-1]) if items else '')
                    base = prev[3] if prev and len(prev) > 4 else None
                    if base is not None and base <= len(items) and (
                            base == 0 or ihash(items[base - 1]) == prev[4]):
                        change = {'a': items[base:], 'n': base, 'k': prev[4]}
                        keys = tail_keys(base, prev[5] if len(prev) > 5 else [])
                        keys += [item_key(stamp, i) for i in range(len(items) - base)]
                    else:
                        keys = [item_key(stamp, i) for i in range(len(items))]
                        change['q'] = keys[-KEEP_KEYS:]
            body[column] = change
            fields[column] = [digest, stamp, self.me, size, tail, keys[-KEEP_KEYS:]]
        if not body:
            return None
        state['deleted'] = ''
        self._save_state(conn, table, row_id, state)
        return self._append(conn, table, row_id, stamp, body)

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
            if row is None or column not in row.keys() or column in rule.local or column in SKIP_ALWAYS \
                    or not self._ours(rule, row, self._single_person(conn)):
                conn.execute('COMMIT')
                return None
            state = self._state(conn, table, row_id)
            prev = state['fields'].get(column) or []
            stamp = prev[1] if len(prev) > 1 and prev[1] and prev[1] != '0' else self.tick(conn)
            change: dict[str, Any] = {'v': self._outgoing(rule, column, row[column])}
            if column in rule.lists and len(prev) > 5 and prev[5]:
                change['q'] = prev[5]
            entry = self._append(conn, table, row_id, stamp, {column: change})
            conn.execute('COMMIT')
            return entry
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()

    # -- apply ---------------------------------------------------------------

    def apply(self, entries: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
        """Apply other devices' entries. Returns (entries to pass on: the ones
        that were new here, plus this device's own changes captured first so
        none is overwritten unseen; columns that need a whole value)."""
        conn = self._conn()
        fresh: list[dict[str, Any]] = []
        needs: list[tuple[str, str, str]] = []
        try:
            conn.execute('BEGIN IMMEDIATE')
            fresh.extend(self._capture_locked(conn))
            seen = {r[0]: int(r[1]) for r in conn.execute('SELECT origin, seq FROM syncseen')}
            tables = self._tables(conn)
            single = self._single_person(conn)
            for entry in entries:
                if not _valid(entry) or entry['o'] == self.me:
                    continue
                if entry['s'] <= seen.get(entry['o'], 0):
                    continue
                self._observe(conn, entry['h'])
                self._store(conn, entry)
                seen[entry['o']] = entry['s']
                conn.execute('INSERT OR REPLACE INTO syncseen (origin, seq) VALUES (?, ?)', (entry['o'], entry['s']))
                fresh.append(entry)
                rule = RULES.get(entry['t'])
                if rule is None or entry['t'] not in tables:
                    continue  # kept to pass on; this version doesn't sync that table
                self._apply_one(conn, rule, entry, single, needs)
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()
        return fresh, needs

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
        state = self._state(conn, table, row_id)
        fields = state['fields']
        if 'del' in body:
            if state['deleted'] and state['deleted'] >= stamp:
                return
            if any(len(f) > 1 and f[1] > stamp for f in fields.values()):
                return  # edited here after that delete
            conn.execute(f'DELETE FROM {_q(table)} WHERE id=?', (row_id,))
            state['deleted'] = stamp
            self._save_state(conn, table, row_id, state)
            return
        if state['deleted'] and state['deleted'] >= stamp:
            return
        columns = self.columns(conn, table)
        row = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
        if row is not None and not self._ours(rule, row, single) and not (
                fields and rule.owner and rule.owner in row.keys() and not row[rule.owner]):
            return  # someone else's row on this install: never written from a device group
        # Deleted here, but another device edited it later: the edit wins and
        # the row comes back. The entry holds only the changed columns, so ask
        # for the rest whole.
        revive = row is None and bool(state['deleted'])
        if revive:
            for column in [c for c in fields if c not in body]:
                fields.pop(column)
        if row is None and not revive:
            other = self._same_thing(conn, rule, row_id, body, single)
            if other:
                keep = min(other, row_id)
                if keep == other:
                    conn.execute('INSERT OR REPLACE INTO syncalias (tbl, old_id, new_id) VALUES (?, ?, ?)',
                                 (table, row_id, other))
                    row_id = other
                else:
                    self._rename(conn, table, other, row_id)
                state = self._state(conn, table, row_id)
                fields = state['fields']
                row = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
        changes: dict[str, Any] = {}
        for column, change in body.items():
            if column not in columns or column in SKIP_ALWAYS or column in rule.local or not isinstance(change, dict):
                continue
            prev = fields.get(column) or []
            prev_stamp = prev[1] if len(prev) > 1 else ''
            if column in rule.lists:
                merged = self._merge_list(row[column] if row is not None else None, change,
                                          prev[5] if len(prev) > 5 else [], prev_stamp, entry)
                if merged is NEED:
                    needs.append((table, row_id, column))
                    conn.execute('INSERT OR IGNORE INTO syncneeds (tbl, row_id, col) VALUES (?, ?, ?)',
                                 (table, row_id, column))
                    continue
                if 'v' in change:
                    conn.execute('DELETE FROM syncneeds WHERE tbl=? AND row_id=? AND col=?', (table, row_id, column))
                if merged is None:
                    continue
                value, items, keys, moved = merged
                if not moved:
                    if prev:
                        fields[column] = [*prev[:5], keys[-KEEP_KEYS:]]
                    continue
                fields[column] = [vhash(value), max(stamp, prev_stamp), entry['o'], len(items),
                                  ihash(items[-1]) if items else '', keys[-KEEP_KEYS:]]
                changes[column] = value
                continue
            if 'v' in change:
                conn.execute('DELETE FROM syncneeds WHERE tbl=? AND row_id=? AND col=?', (table, row_id, column))
            if 'v' not in change or prev_stamp >= stamp:
                continue
            value = change['v']
            fields[column] = [vhash(value), stamp, entry['o'], None, '']
            changes[column] = self._incoming(rule, column, value)
        if changes:
            if row is None:
                names = ['id', *changes]
                marks = ', '.join('?' for _ in names)
                conn.execute(f'INSERT INTO {_q(table)} ({", ".join(_q(n) for n in names)}) VALUES ({marks})',
                             [row_id, *changes.values()])
            else:
                sets = ', '.join(f'{_q(c)} = ?' for c in changes)
                conn.execute(f'UPDATE {_q(table)} SET {sets} WHERE id=?', [*changes.values(), row_id])
        if revive and changes:
            for column in columns:
                if column in SKIP_ALWAYS or column in rule.local or column in body or column == 'id':
                    continue
                needs.append((table, row_id, column))
                conn.execute('INSERT OR IGNORE INTO syncneeds (tbl, row_id, col) VALUES (?, ?, ?)',
                             (table, row_id, column))
        # Columns this device has that the entry didn't name: remember them as
        # known and oldest, so they don't go out as fresh edits.
        current = conn.execute(f'SELECT * FROM {_q(table)} WHERE id=?', (row_id,)).fetchone()
        if current is not None:
            for column in current.keys():
                if column in SKIP_ALWAYS or column in rule.local or column in fields:
                    continue
                value = self._outgoing(rule, column, current[column])
                items = parse_list(value) if column in rule.lists else None
                fields[column] = [vhash(value), '0', '', len(items) if items is not None else None,
                                  ihash(items[-1]) if items else '', []]
        state['deleted'] = ''
        self._save_state(conn, table, row_id, state)

    def _merge_list(self, current: Any, change: dict[str, Any], prev_keys: Any, prev_stamp: str,
                    entry: dict[str, Any]):
        """Merge another device's list change (a chat's messages) into this
        device's list. Items both sides added since they last agreed are all
        kept, ordered by their order keys (the clock of the change that added
        them), so every device ends with the same order whichever way the
        changes reached it. Returns NEED, None, or (value, items, keys, moved)."""
        here = parse_list(current)
        if here is None:
            here = []
        here_k = tail_keys(len(here), prev_keys)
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
                value = change.get('v')
                return value, [], [], True
            there_k = tail_keys(len(there), change.get('q'))
        common = 0
        for a, b in zip(here, there, strict=False):
            if ihash(a) != ihash(b):
                break
            common += 1
        if 'v' in change and common == 0 and here and there:
            # A rewritten list (a compacted chat): the later one wins.
            if prev_stamp >= entry['h']:
                return None
            return json.dumps(there, ensure_ascii=False), there, there_k, True
        prefix_k = [h or t for h, t in zip(here_k[:common], there_k[:common], strict=False)]
        tail = list(zip(here[common:], here_k[common:], strict=False)) \
            + list(zip(there[common:], there_k[common:], strict=False))
        keyed_items = {ihash(x) for x, k in tail if k}
        seen: set[str] = set()
        union: list[tuple[Any, str]] = []
        for item, key in tail:
            mark = key or ('#' + ihash(item))
            if mark in seen or (not key and ihash(item) in keyed_items):
                continue
            seen.add(mark)
            union.append((item, key))
        union.sort(key=lambda pair: pair[1])  # stable: items without a key keep their place, first
        merged = here[:common] + [x for x, _ in union]
        keys = prefix_k + [k for _, k in union]
        if [ihash(x) for x in merged] == [ihash(x) for x in here]:
            return json.dumps(here, ensure_ascii=False), here, keys, False
        return json.dumps(merged, ensure_ascii=False), merged, keys, True

    def _same_thing(self, conn, rule: Rule, row_id: str, body: dict[str, Any], single: bool) -> str:
        """A row here that the incoming new row is really the same as."""
        table = rule.table
        if rule.singleton and rule.owner:
            row = conn.execute(f'SELECT id FROM {_q(table)} WHERE {_q(rule.owner)} = ? AND id != ? ORDER BY id LIMIT 1',
                               (self.owner, row_id)).fetchone()
            return row[0] if row else ''
        if rule.match:
            values = []
            for column in rule.match:
                change = body.get(column)
                if not isinstance(change, dict) or 'v' not in change:
                    return ''
                values.append(change['v'])
            where = ' AND '.join(f'{_q(c)} IS ?' for c in rule.match)
            for row in conn.execute(f'SELECT * FROM {_q(table)} WHERE {where} AND id != ? ORDER BY id',
                                    [*values, row_id]):
                if self._ours(rule, row, single):
                    return row['id']
        return ''

    def _rename(self, conn, table: str, old: str, new: str) -> None:
        """Give a row here the id the other devices use, and point every
        reference in the synced tables at it."""
        conn.execute(f'UPDATE {_q(table)} SET id=? WHERE id=?', (new, old))
        tables = self._tables(conn)
        for other in RULES:
            if other not in tables:
                continue
            for column in self.columns(conn, other):
                if column in SKIP_ALWAYS:
                    continue
                conn.execute(f'UPDATE {_q(other)} SET {_q(column)} = REPLACE({_q(column)}, ?, ?) '
                             f'WHERE typeof({_q(column)}) = \'text\' AND instr({_q(column)}, ?) > 0', (old, new, old))
        state = self._state(conn, table, old)
        conn.execute('DELETE FROM syncstate WHERE tbl=? AND row_id=?', (table, old))
        if not state['new']:
            self._save_state(conn, table, new, state)
        conn.execute('INSERT OR REPLACE INTO syncalias (tbl, old_id, new_id) VALUES (?, ?, ?)', (table, old, new))
        conn.execute('DELETE FROM syncdirty WHERE tbl=? AND row_id=?', (table, old))

    # -- devices -------------------------------------------------------------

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
