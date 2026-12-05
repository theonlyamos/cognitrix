"""Relay a remote run's completion to the install that registered its callback."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from types import SimpleNamespace

from cognitrix.db import Model, sql

logger = logging.getLogger("cognitrix.log")


class TaskCallbackReceipt(Model):
    """The callback payload for one terminal run. Its id is the run id."""
    __table_name__ = 'task_callback_receipts'

    owner_id: str
    task_id: str
    binding_id: str
    status: str
    result: str | None = None
    error: str | None = None
    completed_at: str | None = None
    # Delivery attempts and leases belong to the install holding the binding.
    lease_token: str | None = None
    retry_at: int | None = None
    attempts: int | None = None


def bind_callback(conn, row):
    """Capture the registration before this task's first outgoing change.

    Rotating an address or key creates a new binding. A run already in
    progress keeps the registration that was current when it started.
    """
    args = (row['id'], row['owner_id'], row['callback_url'], row['callback_key_id'])
    binding = conn.execute('SELECT id FROM device_callback_bindings '
                           'WHERE task_id=? AND owner_id=? AND url=? AND key_id=?', args).fetchone()
    if binding is None:
        binding_id = str(uuid.uuid4())
        conn.execute('INSERT INTO device_callback_bindings (id, task_id, owner_id, url, key_id) '
                     'VALUES (?, ?, ?, ?, ?)', (binding_id, *args))
    else:
        binding_id = binding[0]
    if row['callback_binding'] != binding_id:
        conn.execute('UPDATE tasks SET callback_binding=? WHERE id=?', (binding_id, row['id']))
        return conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone()
    return row


async def queue_receipt(task, run) -> bool:
    """Durably hand off a callback using the same idempotency key as local delivery."""
    owner_id = getattr(run, 'callback_owner_id', None) or getattr(task, 'owner_id', None)
    if not owner_id:
        return False
    await sql.run(
        'INSERT OR IGNORE INTO task_callback_receipts '
        '(id, owner_id, task_id, binding_id, status, result, error, completed_at) '
        'VALUES (:id, :owner, :task, :binding, :status, :result, :error, :completed_at)',
        {'id': run.id, 'owner': owner_id, 'task': run.task_id, 'binding': run.callback_binding,
         'status': run.status.value, 'result': run.result, 'error': run.error, 'completed_at': run.completed_at},
    )
    return True


async def deliver_receipts() -> None:
    from cognitrix.devices import homes

    if not homes.grouped():
        return
    # A receipt can only address this person's local registration for this task.
    candidates = await sql.fetch(
        'SELECT r.id, r.task_id, b.key_id, b.url FROM task_callback_receipts r '
        'JOIN device_callback_bindings b ON b.id=r.binding_id AND b.task_id=r.task_id AND b.owner_id=r.owner_id '
        'WHERE COALESCE(r.retry_at,0)<=:now ORDER BY COALESCE(r.retry_at,0), r.id LIMIT 4',
        {'now': int(time.time())},
    )
    await asyncio.gather(*(_deliver_one(row) for row in candidates))


async def _deliver_one(row) -> None:
    from cognitrix.tasks.repository import (
        DEFAULT_NOTIFICATION_LEASE_SECONDS,
        MAX_NOTIFICATION_ATTEMPTS,
        NOTIFICATION_BACKOFF_SECONDS,
    )
    from cognitrix.utils.webhooks import notify_completion

    now = int(time.time())
    token = str(uuid.uuid4())
    claimed = await sql.run(
        'UPDATE task_callback_receipts SET lease_token=:token, retry_at=:expires, attempts=COALESCE(attempts,0)+1 '
        'WHERE id=:id AND COALESCE(retry_at,0)<=:now',
        {'token': token, 'expires': now + DEFAULT_NOTIFICATION_LEASE_SECONDS, 'id': row['id'], 'now': now},
    )
    if claimed != 1:
        return
    receipt = await TaskCallbackReceipt.get(row['id'])
    if receipt is None:
        return
    condition = {'id': receipt.id, 'lease_token': token}
    if not await sql.fetch('SELECT 1 FROM device_callback_outcomes WHERE run_id=:id AND binding_id=:binding',
                           {'id': receipt.id, 'binding': receipt.binding_id}):
        task = SimpleNamespace(id=row['task_id'], callback_key_id=row['key_id'], callback_url=row['url'])
        delivered = await notify_completion(task, receipt)
        attempt = int(receipt.attempts or 1)
        if not delivered and attempt < MAX_NOTIFICATION_ATTEMPTS:
            delay = NOTIFICATION_BACKOFF_SECONDS[min(attempt - 1, len(NOTIFICATION_BACKOFF_SECONDS) - 1)]
            await TaskCallbackReceipt.update_one(condition, {'lease_token': None, 'retry_at': int(time.time()) + delay})
            return
        if not delivered:
            logger.warning("Device callback exhausted retries for run %s", receipt.id)
        # Retain a small local outcome across sync and restarts. A retried handoff
        # after the receipt was removed must not send the callback a second time.
        await sql.run(
            'INSERT OR REPLACE INTO device_callback_outcomes (run_id, binding_id, outcome) '
            'SELECT id, binding_id, :outcome FROM task_callback_receipts WHERE id=:id AND lease_token=:lease_token',
            {**condition, 'outcome': 'delivered' if delivered else 'failed'},
        )
    await TaskCallbackReceipt.delete_many(condition)
