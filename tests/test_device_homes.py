"""Tasks sync with a home device that runs them (cognitrix/devices/homes.py)."""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest
from test_device_sync import pair, sync, template  # noqa: F401 - fixtures

from cognitrix.devices import homes
from cognitrix.devices import service as service_module

pytestmark = pytest.mark.sqlite_only


def _task(d, title: str, **extra) -> str:
    task_id = str(uuid.uuid4())
    cols = {'id': task_id, 'title': title, 'description': 'Check the inbox', 'owner_id': d.owner, **extra}
    d.run(f'INSERT INTO tasks ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return task_id


def test_a_task_reaches_the_other_device_with_the_device_it_was_made_on_as_home(pair):
    a, b = pair
    task_id = _task(a, 'Morning digest', computer='pc-1', pid='123')
    sync(a, b)
    row = b.one('SELECT * FROM tasks WHERE id=?', task_id)
    assert row['title'] == 'Morning digest' and row['owner_id'] == 'user-b'
    assert row['home_device'] == 'aaaa' == a.one('SELECT home_device FROM tasks WHERE id=?', task_id)[0]
    # Its paired PC and process are the device's own.
    assert row['computer'] is None and row['pid'] is None
    # A home picked by hand stays as picked, on both.
    b.run('UPDATE tasks SET home_device=? WHERE id=?', 'bbbb', task_id)
    sync(a, b)
    assert a.one('SELECT home_device FROM tasks WHERE id=?', task_id)[0] == 'bbbb'


def test_who_asked_for_a_run_becomes_the_person_on_the_other_device(pair):
    a, b = pair
    task_id = _task(a, 'Nightly report', schedule_requested_by=a.owner, schedule_authority_kind='jwt',
                    schedule_authority_id=a.owner, wake_requested_by=a.owner, wake_authority_kind='api_key',
                    wake_authority_id='key-on-a')
    trigger_id = str(uuid.uuid4())
    a.run('INSERT INTO task_triggers (id, task_id, owner_id, token_hash, requested_by, authority_kind, authority_id) '
          'VALUES (?, ?, ?, ?, ?, ?, ?)', trigger_id, task_id, a.owner, 'hash', a.owner, 'jwt', a.owner)
    sync(a, b)
    row = b.one('SELECT * FROM tasks WHERE id=?', task_id)
    assert row['schedule_requested_by'] == row['schedule_authority_id'] == row['wake_requested_by'] == 'user-b'
    # An API key stays on the install it was made on: its id goes as it is.
    assert row['wake_authority_id'] == 'key-on-a'
    trig = b.one('SELECT * FROM task_triggers WHERE id=?', trigger_id)
    assert trig['requested_by'] == trig['authority_id'] == 'user-b'
    # ...and comes back as the person there.
    b.run('UPDATE tasks SET schedule_requested_by=?, title=? WHERE id=?', 'user-b', 'Nightly digest', task_id)
    sync(a, b)
    assert a.one('SELECT schedule_requested_by, title FROM tasks WHERE id=?', task_id)[:] == (a.owner, 'Nightly digest')


def test_a_webhook_trigger_syncs_without_its_one_time_secret(pair):
    a, b = pair
    task_id = _task(a, 'On deploy')
    trigger_id = str(uuid.uuid4())
    a.run('INSERT INTO task_triggers (id, task_id, owner_id, token_hash, pending_secret) VALUES (?, ?, ?, ?, ?)',
          trigger_id, task_id, a.owner, 'hash', 'shown-once')
    sync(a, b)
    row = b.one('SELECT * FROM task_triggers WHERE id=?', trigger_id)
    assert row['token_hash'] == 'hash' and row['task_id'] == task_id and row['pending_secret'] is None


class _Engine:
    owner = 'me'

    def __init__(self, rows):
        self.rows = rows

    def devices(self):
        return self.rows


def _group(monkeypatch, me: str, online=(), seen: dict[str, float] | None = None):
    rows = [{'id': 'laptop', 'added_at': '2026-12-01 00:00:00', 'name': 'Laptop'},
            {'id': 'vps', 'added_at': '2026-12-02 00:00:00', 'name': 'VPS'},
            {'id': 'pc', 'added_at': '2026-12-03 00:00:00', 'name': 'Home PC'}]
    peers = {k: {'seen_at': int(v)} for k, v in (seen or {}).items()}
    svc = SimpleNamespace(engine=_Engine(rows), home=SimpleNamespace(identity=lambda: SimpleNamespace(id=me)),
                          channels={d: object() for d in online}, _settings=lambda: {'peers': peers})
    monkeypatch.setattr(service_module, '_service', svc)
    return svc


def test_without_a_group_everything_runs_here(monkeypatch):
    monkeypatch.setattr(service_module, '_service', None)
    assert homes.runs_here(SimpleNamespace(home_device='elsewhere'))
    assert homes.jobs_here()


def test_only_the_home_device_runs_a_task_while_it_is_around(monkeypatch):
    now = time.time()
    task = SimpleNamespace(home_device='vps')
    due = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 3600))
    _group(monkeypatch, 'laptop', online=['vps'])
    assert not homes.runs_here(task, due, now)
    _group(monkeypatch, 'vps')
    assert homes.runs_here(task, due, now)
    # Not online, but heard from five minutes ago: still its home's.
    _group(monkeypatch, 'laptop', seen={'vps': now - 300})
    assert not homes.runs_here(task, due, now)
    # A task without a home yet runs where it is.
    assert homes.runs_here(SimpleNamespace(home_device=None), due, now)


def test_one_device_takes_over_a_run_due_for_ten_minutes_while_its_home_is_away(monkeypatch):
    now = time.time()
    task = SimpleNamespace(home_device='vps')
    long_due = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 900))
    just_due = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 60))
    away = {'vps': now - 3600}
    # The laptop (first in the group) takes it, once it has been due ten minutes.
    _group(monkeypatch, 'laptop', online=['pc'], seen=away)
    assert homes.runs_here(task, long_due, now)
    assert not homes.runs_here(task, just_due, now)
    # The Home PC leaves it to the laptop, which is online.
    _group(monkeypatch, 'pc', online=['laptop'], seen=away)
    assert not homes.runs_here(task, long_due, now)
    # ...unless the laptop is away too.
    _group(monkeypatch, 'pc', seen={**away, 'laptop': now - 3600})
    assert homes.runs_here(task, long_due, now)


def test_a_run_set_up_with_an_api_key_stays_on_its_home(monkeypatch):
    now = time.time()
    task = SimpleNamespace(home_device='vps')
    long_due = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 900))
    _group(monkeypatch, 'laptop', seen={'vps': now - 3600})
    assert homes.runs_here(task, long_due, now, 'jwt')
    assert not homes.runs_here(task, long_due, now, 'api_key')


def test_a_trigger_whose_home_went_away_before_its_first_look_is_taken_over(monkeypatch):
    now = time.time()
    made = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now - 900))
    trigger = SimpleNamespace(checked_at=None, created_at=made)
    assert homes.trigger_due(trigger) == made
    _group(monkeypatch, 'laptop', seen={'vps': now - 3600})
    assert homes.runs_here(SimpleNamespace(home_device='vps'), homes.trigger_due(trigger), now)


def test_a_task_whose_home_left_the_group_goes_to_the_jobs_device(monkeypatch):
    task = SimpleNamespace(home_device='old-phone')
    _group(monkeypatch, 'laptop')
    assert homes.runs_here(task)
    _group(monkeypatch, 'vps', online=['laptop'])
    assert not homes.runs_here(task)


def test_background_jobs_run_on_the_first_device_that_is_around(monkeypatch):
    now = time.time()
    _group(monkeypatch, 'laptop')
    assert homes.jobs_here(now)
    _group(monkeypatch, 'vps', online=['laptop'])
    assert not homes.jobs_here(now)
    _group(monkeypatch, 'vps', seen={'laptop': now - 3600})
    assert homes.jobs_here(now)
    _group(monkeypatch, 'pc', online=['vps'], seen={'laptop': now - 3600})
    assert not homes.jobs_here(now)


def test_other_people_on_the_install_keep_their_jobs_here(monkeypatch):
    now = time.time()
    _group(monkeypatch, 'vps', online=['laptop'])
    assert not homes.jobs_here_for('me', now)  # the group owner's: the laptop runs them
    assert homes.jobs_here_for('someone-else', now)
