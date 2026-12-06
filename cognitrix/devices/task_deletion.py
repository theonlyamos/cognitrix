"""Apply a synced task deletion against this install's durable run reservation."""
from __future__ import annotations

import sqlite3


def admission_tombstone(conn: sqlite3.Connection, task_id: str) -> str | None:
    row = conn.execute('SELECT deleted_at FROM task_run_heads WHERE id = ?', (task_id,)).fetchone()
    return row[0] if row else None


def receive_tombstone(conn: sqlite3.Connection, task_id: str, deleted_at: str | None) -> str | None:
    """Close admission now, and keep the task visible until its local run finishes.

    Engine.apply holds the SQLite write lock. Bumping the same head version
    used by RunRepository._reserve_head serializes this with new admissions.
    Releasing a run finalizes its deletion even if device sync has since stopped.
    """
    if not deleted_at:
        # A newer full-row edit from an offline peer cannot revive a deletion.
        head = conn.execute('SELECT active_run_id, deleted_at FROM task_run_heads WHERE id = ?',
                            (task_id,)).fetchone()
        return head[1] if head and not head[0] else None

    # Pre-head runs still count. An existing pre-insert reservation in the
    # head is preserved, even though its run is not visible yet.
    legacy = conn.execute("SELECT id FROM task_runs WHERE task_id = ? "
                          "AND status IN ('queued', 'running', 'cancelling') LIMIT 1", (task_id,)).fetchone()
    active = legacy[0] if legacy else None
    conn.execute("""
        INSERT INTO task_run_heads (id, task_id, latest_run_id, active_run_id, deleted_at,
                                    version, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT(id) DO UPDATE SET
            deleted_at = COALESCE(task_run_heads.deleted_at, excluded.deleted_at),
            active_run_id = COALESCE(task_run_heads.active_run_id, excluded.active_run_id),
            version = COALESCE(task_run_heads.version, 0) + 1
        """, (task_id, task_id, active, active, deleted_at))
    head = conn.execute('SELECT active_run_id, deleted_at FROM task_run_heads WHERE id = ?',
                        (task_id,)).fetchone()
    if not head[0]:
        return head[1]
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS task_finish_synced_delete
        AFTER UPDATE OF active_run_id ON task_run_heads
        WHEN OLD.active_run_id IS NOT NULL AND NEW.active_run_id IS NULL AND NEW.deleted_at IS NOT NULL
        BEGIN
            UPDATE tasks SET deleted_at = NEW.deleted_at, schedule_enabled = 0, next_run_at = NULL,
                wake_pending = 0, autostart = 0 WHERE id = NEW.id;
        END
        """)
    return None
