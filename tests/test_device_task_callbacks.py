# ruff: noqa: F811 - pytest injects the imported device fixtures by name.
"""Callbacks follow a task without copying the registered URL or signing key."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from odbms import DBMS
from test_device_sync import pair, sync, template  # noqa: F401

from cognitrix.devices import callbacks, homes
from cognitrix.tasks.run import TaskRunStatus

pytestmark = pytest.mark.sqlite_only


@pytest.mark.asyncio
async def test_remote_completion_uses_origin_registration_once(pair, monkeypatch):
    a, b = pair
    a.run("INSERT INTO tasks (id,title,description,owner_id,callback_url,callback_key_id) VALUES (?,?,?,?,?,?)",
          'task', 'build', 'test', a.owner, 'https://example.test/secret', 'local-key')
    sync(a, b)
    remote = b.one("SELECT * FROM tasks WHERE id='task'")
    assert remote['callback_binding'] and not remote['callback_url'] and not remote['callback_key_id']
    assert 'example.test' not in json.dumps(a.engine.entries_after({}))

    # The destination snapshots the binding on admission. Rotating it on the
    # registering device before completion cannot redirect an outstanding run.
    run = SimpleNamespace(id='run', task_id='task', callback_owner_id=b.owner, callback_binding=remote['callback_binding'], status=TaskRunStatus.COMPLETED,
                          result='finished', error=None, completed_at='2026-01-01 12:00:00')
    a.run("UPDATE tasks SET callback_url=? WHERE id='task'", 'https://example.test/new')
    await DBMS.initialize_async('sqlite', database=str(b.path))
    task = SimpleNamespace(id='task', owner_id=b.owner)
    assert all(await asyncio.gather(callbacks.queue_receipt(task, run), callbacks.queue_receipt(task, run)))
    monkeypatch.setattr(homes, 'grouped', lambda: True)
    delivered = []

    async def notify(target, receipt):
        delivered.append((target.callback_url, target.callback_key_id, receipt.id, receipt.result))
        return True

    monkeypatch.setattr('cognitrix.utils.webhooks.notify_completion', notify)
    await callbacks.deliver_receipts()
    assert not delivered
    sync(a, b)
    await DBMS.initialize_async('sqlite', database=str(a.path))
    await asyncio.gather(callbacks.deliver_receipts(), callbacks.deliver_receipts())
    assert delivered == [('https://example.test/secret', 'local-key', 'run', 'finished')]
    sync(a, b)
    assert b.one("SELECT id FROM task_callback_receipts WHERE id='run'") is None
    # If the sender crashed before acknowledging the enqueue, it can submit the
    # same run again, even after the local definition was archived.
    await DBMS.initialize_async('sqlite', database=str(b.path))
    assert await callbacks.queue_receipt(SimpleNamespace(id='task'), run)
    sync(a, b)
    await DBMS.initialize_async('sqlite', database=str(a.path))
    await callbacks.deliver_receipts()
    assert len(delivered) == 1
    assert a.one("SELECT id FROM task_callback_receipts WHERE id='run'") is None


@pytest.mark.asyncio
async def test_fresh_join_retains_only_local_history_lookup(pair):
    from cognitrix.api.routes.tasks import _task_for_history, _visible_task

    a, _ = pair
    a.run("INSERT INTO tasks (id,title,description,owner_id) VALUES ('old','Old task','d',?)", a.owner)
    a.run("INSERT INTO task_runs (id,task_id,status) VALUES ('prior','old','completed')")
    a.engine.drop_owned()
    await DBMS.initialize_async('sqlite', database=str(a.path))
    assert await _visible_task('old') is None
    archived = await _task_for_history('old')
    assert archived.owner_id == a.owner and archived.title == 'Old task'
    assert all(e['r'] != 'old' for e in a.engine.capture())


@pytest.mark.asyncio
async def test_exhausted_origin_delivery_removes_receipt_from_peers(pair, monkeypatch):
    from cognitrix.tasks.repository import MAX_NOTIFICATION_ATTEMPTS

    a, b = pair
    a.run("INSERT INTO tasks (id,owner_id,callback_url,callback_key_id) VALUES (?,?,?,?)",
          't', a.owner, 'https://example.test/callback', 'key')
    sync(a, b)
    binding = b.one("SELECT callback_binding FROM tasks WHERE id='t'")[0]
    await DBMS.initialize_async('sqlite', database=str(b.path))
    run = SimpleNamespace(id='r', task_id='t', callback_binding=binding, status=TaskRunStatus.FAILED,
                          result=None, error='error details', completed_at='2026-01-01 00:00:00')
    assert await callbacks.queue_receipt(SimpleNamespace(owner_id=b.owner), run)
    sync(a, b)
    await DBMS.initialize_async('sqlite', database=str(a.path))
    monkeypatch.setattr(homes, 'grouped', lambda: True)

    async def unavailable(task, receipt):
        return False

    monkeypatch.setattr('cognitrix.utils.webhooks.notify_completion', unavailable)
    await callbacks.deliver_receipts()
    assert (await callbacks.TaskCallbackReceipt.get('r')).attempts == 1
    a.run("UPDATE task_callback_receipts SET retry_at=0, attempts=? WHERE id='r'", MAX_NOTIFICATION_ATTEMPTS - 1)
    await callbacks.deliver_receipts()
    assert a.one("SELECT outcome FROM device_callback_outcomes WHERE run_id='r'")[0] == 'failed'
    sync(a, b)
    assert b.one("SELECT id FROM task_callback_receipts WHERE id='r'") is None
