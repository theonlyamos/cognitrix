"""Preserve a group's task clocks across a local pause and later rejoin."""
from __future__ import annotations

import json
from contextlib import contextmanager

# Only these settings/definitions change when a device leaves. Run history,
# other people's rows, and rows added after the departure are independent.
_COLUMNS = {
    'tasks': ('home_device', 'schedule_enabled', 'next_run_at', 'wake_pending', 'wake_at'),
    'task_triggers': ('enabled',),
    'proactivity_settings': ('level',),
    'memory_settings': ('review_enabled', 'dream_enabled'),
}
_TABLES = tuple(_COLUMNS)
_MARKS = ', '.join('?' for _ in _TABLES)


def _rows(conn, owner, tables):
    rows = {}
    for table, columns in _COLUMNS.items():
        if table not in tables:
            continue
        settings = table in ('memory_settings', 'proactivity_settings')
        select = '*' if settings else 'id, ' + ', '.join(columns)
        owner_col = 'user_id' if settings else 'owner_id'
        for row in conn.execute(f'SELECT {select} FROM {table} WHERE {owner_col} = ?', (owner,)):
            rows[table, row['id']] = dict(row)
    return rows


@contextmanager
def remember_pause(conn, group_id, owner, tables):
    """Save only the departure edits; later edits to a retained copy still merge."""
    conn.execute('CREATE TABLE IF NOT EXISTS device_departure (group_id TEXT, owner TEXT)')
    if conn.execute('SELECT 1 FROM device_departure WHERE group_id=? AND owner=?', (group_id, owner)).fetchone():
        yield False  # a crash after the database commit but before marking group.json
        return
    conn.execute('INSERT INTO device_departure VALUES (?, ?)', (group_id, owner))
    # Preserve the old clocks and entries so a keep-and-merge back into this
    # same group can compare edits and still forward the old entries to peers.
    for source in ('syncstate', 'synclog'):
        conn.execute(f'CREATE TABLE device_departure_{source} AS SELECT * FROM {source} WHERE tbl IN ({_MARKS})',
                     _TABLES)
    conn.execute('CREATE TABLE device_departure_edits (tbl TEXT, row_id TEXT, previous TEXT, paused TEXT)')
    before = _rows(conn, owner, tables)
    yield True
    for (table, row_id), after in _rows(conn, owner, tables).items():
        prior = before.get((table, row_id))
        if prior == after:
            continue
        # A pause can create a settings row where the owner used defaults. Keep
        # its whole initial value so it can be removed if nobody edited it.
        previous = None if prior is None else {c: prior[c] for c in _COLUMNS[table] if prior[c] != after[c]}
        paused = after if prior is None else {c: after[c] for c in previous}
        conn.execute('INSERT INTO device_departure_edits VALUES (?, ?, ?, ?)',
                     (table, row_id, json.dumps(previous), json.dumps(paused)))


def resume(conn, group_id, owner, tables):
    if 'device_departure' not in tables:
        return
    same_group = conn.execute('SELECT 1 FROM device_departure WHERE group_id=? AND owner=?',
                              (group_id, owner)).fetchone()
    if same_group:
        for source in ('syncstate', 'synclog'):
            conn.execute(f'INSERT OR IGNORE INTO {source} SELECT * FROM device_departure_{source}')
        # A row deleted while detached can have no insert/update trigger to
        # mark it on rejoin. Its restored clock lets capture send the deletion.
        conn.execute('INSERT OR IGNORE INTO syncdirty (tbl, row_id) SELECT tbl, row_id FROM device_departure_syncstate')
        for edit in conn.execute('SELECT * FROM device_departure_edits'):
            table, row_id = edit['tbl'], edit['row_id']
            if table not in _COLUMNS or table not in tables:
                continue
            row = conn.execute(f'SELECT * FROM {table} WHERE id=?', (row_id,)).fetchone()
            if row is None:
                continue
            prior, paused = json.loads(edit['previous']), json.loads(edit['paused'])
            if prior is None:
                if dict(row) == paused:
                    conn.execute(f'DELETE FROM {table} WHERE id=?', (row_id,))
                    continue
                # The local pause materialized defaults, then the user edited
                # some preference. Preserve their edits and restore the defaults.
                from cognitrix.assistant.proactivity import DEFAULT_LEVEL
                prior = ({'level': DEFAULT_LEVEL} if table == 'proactivity_settings'
                         else {'review_enabled': True, 'dream_enabled': True})
            restore = {c: prior[c] for c in _COLUMNS[table] if c in prior and row[c] == paused[c]}
            if restore:
                assignments = ', '.join(f'{c}=?' for c in restore)
                conn.execute(f'UPDATE {table} SET {assignments} WHERE id=?', (*restore.values(), row_id))
    for suffix in ('_syncstate', '_synclog', '_edits', ''):
        conn.execute(f'DROP TABLE IF EXISTS device_departure{suffix}')
