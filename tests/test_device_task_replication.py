# ruff: noqa: F811 - pytest injects the imported device fixtures by name.
"""Replication of existing tasks, execution principals and complete schedule policies."""
import json

import pytest
from test_device_sync import pair, sync, template  # noqa: F401

pytestmark = pytest.mark.sqlite_only


def test_backfills_existing_rows_and_replays_acknowledged_entries(pair):
    a, b = pair
    for d in pair:
        d.run("DELETE FROM syncmeta WHERE key='initialized:tasks'")
        for name in ('ins', 'upd', 'del'):
            d.run(f'DROP TRIGGER sync_{name}_tasks')
    a.run("INSERT INTO tasks (id, owner_id, title) VALUES ('pre-upgrade', ?, 'existing')", a.owner)
    b.run("INSERT INTO synclog (origin, seq, hlc, tbl, row_id, body) VALUES (?, ?, ?, ?, ?, ?)",
          'aaaa', 7, '170000000000000000aaaa', 'tasks', 'relayed',
          json.dumps({'title': {'v': 'received while old'}, 'owner_id': {'v': '@me'},
                      'home_device': {'v': 'aaaa'}, 'callback_url': {'v': 'private'}}))
    b.run("INSERT OR REPLACE INTO syncseen (origin, seq) VALUES ('aaaa', 7)")
    for d in pair:
        d.engine.setup()
    assert b.one("SELECT title, owner_id, home_device FROM tasks WHERE id='relayed'")[:] == (
        'received while old', b.owner, 'aaaa')
    assert 'private' not in b.one("SELECT body FROM synclog WHERE row_id='relayed'")[0]
    entries = a.engine.capture()
    assert any(e['r'] == 'pre-upgrade' and e['b']['home_device']['v'] == 'aaaa' for e in entries)
    b.engine.capture()  # replayed rows are not fresh local edits
    b.engine.setup()
    assert b.engine.capture() == []


def test_disconnected_schedule_edits_select_one_policy(pair):
    a, b = pair
    a.run("INSERT INTO tasks (id,owner_id,title) VALUES ('t',?, 'daily')", a.owner)
    sync(a, b)
    a.run("UPDATE tasks SET schedule_interval=3600, schedule_enabled=1 WHERE id='t'")
    b.run("UPDATE tasks SET schedule_cron='0 8 * * *', schedule_enabled=1 WHERE id='t'")
    changes = [d.engine.capture() for d in pair]
    b.engine.apply(changes[0])
    a.engine.apply(changes[1])
    policies = [d.one("SELECT schedule_interval, schedule_cron FROM tasks WHERE id='t'")[:] for d in pair]
    assert policies[0] == policies[1]
    assert policies[0] in ((3600, None), (None, '0 8 * * *'))


def test_only_eligible_rows_get_a_device_and_bound_trigger_sources_stay_private(pair):
    a, b = pair
    a.run("INSERT INTO tasks (id,owner_id,title) VALUES ('other','another-person','private')")
    a.run("INSERT INTO task_triggers (id, owner_id, kind, source_id, cursor, credential_name) "
          "VALUES ('tr', ?, 'folder', '/private', 'file-list', 'RELEASE')", a.owner)
    sync(a, b)
    assert a.one("SELECT home_device FROM tasks WHERE id='other'")[0] is None
    assert b.one("SELECT id FROM tasks WHERE id='other'") is None
    assert b.one("SELECT source_id,cursor,credential_name,source_device FROM task_triggers WHERE id='tr'")[:] == (
        None, None, None, 'aaaa')
    assert a.engine.full_entry('task_triggers', 'tr', 'cursor') is None
    a.run("INSERT INTO tasks (id, owner_id, title, results) VALUES ('local-run', ?, 'task', ?)",
          a.owner, json.dumps(['only on the runner']))
    sync(a, b)
    assert a.engine.full_entry('tasks', 'local-run', 'results') is None
    assert b.one("SELECT results FROM tasks WHERE id='local-run'")[0] is None


def test_portable_trigger_cursor_can_arrive_before_the_initial_snapshot(pair):
    a, b = pair
    a.run("INSERT INTO task_triggers (id, owner_id, kind, cursor) VALUES ('tr', ?, 'feed', 'first')", a.owner)
    initial = a.engine.capture()
    a.run("UPDATE task_triggers SET cursor='latest' WHERE id='tr'")
    update = a.engine.capture()
    b.engine.apply(update)
    b.engine.apply(initial)
    assert b.one("SELECT cursor FROM task_triggers WHERE id='tr'")[0] == 'latest'


def test_upgrade_preserves_the_same_creator_on_previously_materialized_copies(pair):
    from cognitrix.devices.engine import vhash

    a, b = pair
    stamp = '170000000000000000aaaa'
    record = {col: [vhash(value), stamp, 'aaaa'] for col, value in {
        'created_at': 'old', 'source_id': '/local', 'credential_name': 'OLD'}.items()}
    for d in pair:
        d.run("DELETE FROM syncmeta WHERE key IN ('initialized:tasks','initialized:task_triggers')")
        d.run("INSERT INTO tasks (id,owner_id,home_device,title,callback_url,callback_key_id) "
              "VALUES ('task',?,'bbbb','old','https://callback.invalid',?)", d.owner, 'key' if d is a else None)
        d.run("INSERT INTO task_triggers (id,owner_id,task_id,kind,source_id,credential_name) "
              "VALUES ('trigger',?,'task','folder','/local','OLD')", d.owner)
        for table, row_id in (('tasks', 'task'), ('task_triggers', 'trigger')):
            d.run("INSERT INTO syncstate (tbl,row_id,fields) VALUES (?,?,?)", table, row_id, json.dumps(record))
        d.engine.setup()
        assert d.one("SELECT automation_budget_device,home_device FROM tasks WHERE id='task'")[:] == ('aaaa', 'bbbb')
        assert d.one("SELECT source_device FROM task_triggers WHERE id='trigger'")[0] == 'aaaa'
    assert a.one("SELECT source_id,credential_name FROM task_triggers WHERE id='trigger'")[:] == ('/local', 'OLD')
    assert b.one("SELECT source_id,credential_name FROM task_triggers WHERE id='trigger'")[:] == (None, None)
    assert a.one("SELECT callback_url FROM tasks WHERE id='task'")[0]
    assert b.one("SELECT callback_url FROM tasks WHERE id='task'")[0] is None


def test_foreign_group_cannot_reassign_a_local_archive(pair):
    a, b = pair
    b.run("INSERT INTO device_task_history (id,owner_id,title) VALUES ('task','former-owner','Old task')")
    a.run("INSERT INTO tasks (id,owner_id,title) VALUES ('task',?, 'replacement')", a.owner)
    sync(a, b)
    assert b.one("SELECT id FROM tasks WHERE id='task'") is None
    assert b.one("SELECT owner_id FROM device_task_history WHERE id='task'")[0] == 'former-owner'


def test_incomplete_trigger_has_no_local_source_until_its_creator_arrives(pair):
    from cognitrix.devices.tables import UNKNOWN_DEVICE

    a, b = pair
    a.run("INSERT INTO task_triggers (id, owner_id, task_id, kind) VALUES ('bound', ?, 'task', 'folder')", a.owner)
    initial = a.engine.capture()
    a.run("UPDATE task_triggers SET name='edited' WHERE id='bound'")
    b.engine.apply(a.engine.capture())
    assert b.one("SELECT source_device FROM task_triggers WHERE id='bound'")[0] == UNKNOWN_DEVICE
    assert b.engine.full_entry('task_triggers', 'bound', 'source_device') is None
    b.engine.apply(initial)
    assert b.one("SELECT source_device FROM task_triggers WHERE id='bound'")[0] == 'aaaa'
