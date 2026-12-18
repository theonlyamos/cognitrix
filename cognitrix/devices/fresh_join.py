"""Keep a fresh join from removing the working data of an admitted task run."""
from __future__ import annotations

import sqlite3
from contextlib import closing

from cognitrix.db.sqlite_tuning import SQLITE_CONNECT_TIMEOUT_SECONDS, apply_sqlite_pragmas

PAUSED = 'Task starts are paused while this device finishes a fresh join.'
ARCHIVED = 'This task ID is reserved for local run history.'


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)
    apply_sqlite_pragmas(conn)
    return conn


def active_runs(conn: sqlite3.Connection, owner: str) -> bool:
    # A reservation may already exist although its run has not been inserted.
    return bool(conn.execute("""
        SELECT 1 FROM tasks t WHERE t.owner_id = ? AND (
            EXISTS (SELECT 1 FROM task_run_heads h WHERE h.id=t.id AND h.active_run_id IS NOT NULL) OR
            EXISTS (SELECT 1 FROM task_runs r WHERE r.task_id=t.id AND r.status IN ('queued','running','cancelling'))
        ) LIMIT 1
        """, (owner,)).fetchone())


def busy(path: str, owner: str) -> bool:
    with closing(_connect(path)) as conn:
        return active_runs(conn, owner)


def pause_starts(path: str, owner: str, token: str) -> bool:
    """Close new head reservations for this person after an authenticated welcome."""
    with closing(_connect(path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute("SELECT 1 FROM syncmeta WHERE key='completed_fresh_join' AND value=?", (token,)).fetchone():
            return False  # deletion committed before the group file was updated
        conn.execute('CREATE TABLE IF NOT EXISTS device_fresh_join '
                     '(owner_id TEXT PRIMARY KEY, operation TEXT NOT NULL)')
        conn.execute('INSERT OR REPLACE INTO device_fresh_join VALUES (?, ?)', (owner, token))
        for suffix, event in (('insert', 'INSERT'), ('update', 'UPDATE OF active_run_id')):
            changed = 'NEW.active_run_id IS NOT OLD.active_run_id AND ' if suffix == 'update' else ''
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS device_pause_run_{suffix} BEFORE {event} ON task_run_heads
                WHEN NEW.active_run_id IS NOT NULL AND {changed}
                     EXISTS (SELECT 1 FROM tasks t JOIN device_fresh_join f ON f.owner_id=t.owner_id
                             WHERE t.id=NEW.id)
                     AND NOT EXISTS (SELECT 1 FROM task_runs WHERE id=NEW.active_run_id AND task_id=NEW.id)
                BEGIN SELECT RAISE(ABORT, '{PAUSED}'); END""")
    return True


def protect_history(conn: sqlite3.Connection) -> None:
    # Peers may restore the original owner's task when rejoining a group.
    # A create racing the fresh-join transaction cannot take its history.
    for suffix, event in (('insert', 'INSERT'), ('update', 'UPDATE OF id, owner_id')):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS device_task_owner_{suffix} BEFORE {event} ON tasks
            WHEN EXISTS (SELECT 1 FROM device_task_history h
                         WHERE h.id=NEW.id AND h.owner_id IS NOT NEW.owner_id)
            BEGIN SELECT RAISE(ABORT, '{ARCHIVED}'); END""")
