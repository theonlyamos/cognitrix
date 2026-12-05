# ruff: noqa: F811 - pytest injects the imported device fixtures by name.
"""Automation run caps span the owner's devices while run history stays local."""
from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_device_sync import _pair, _until, pair, sync, template, two  # noqa: F401 - fixtures

from cognitrix.devices import automation_budget as budget
from cognitrix.devices import service

pytestmark = pytest.mark.sqlite_only


@pytest.fixture
def grouped_task(pair):
    a, b = pair
    for d in pair:
        budget.prepare_group(d.engine, 'original')
        for member in pair:
            d.engine.put_device(member.engine.me, added_at='2026-12-01 00:00:00')
    task_id = str(uuid4())
    a.run('INSERT INTO tasks (id,title,owner_id,max_runs_per_day,automation_budget_device) '
          'VALUES (?,?,?,?,?)', task_id, 'Inbox', a.owner, 1, a.engine.me)
    sync(a, b)
    return a, b, task_id


def _insert_run(device, task_id, run_id):
    device.run('INSERT INTO task_runs (id,task_id,trigger_kind,created_at) VALUES (?,?,?,?)',
               run_id, task_id, 'webhook', datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S'))


async def test_simultaneous_webhooks_on_different_devices_share_one_slot(grouped_task):
    a, b, task = grouped_task
    now = time.time()
    results = await asyncio.gather(*[asyncio.to_thread(budget._reserve, a.engine, peer, task, peer, peer, now)
                                     for peer in (a.engine.me, b.engine.me)])
    assert sorted(results) == ['allowed', 'full']
    for peer, result in zip([a.engine.me, b.engine.me], results, strict=True):
        # A lost reply can be requested again; two distinct runs cannot both win.
        assert budget._reserve(a.engine, peer, task, peer, peer, now + 1) == result
    assert budget._reserve(a.engine, b.engine.me, task, 'new', 'new', now + budget.WINDOW + 2) == 'allowed'


def test_pre_group_runs_count_and_a_local_grant_and_its_run_count_once(grouped_task):
    a, b, task = grouped_task
    now = time.time()
    _insert_run(a, task, 'old')
    assert budget._reserve(a.engine, b.engine.me, task, 'one', 'one', now) == 'full'
    a.run('UPDATE tasks SET max_runs_per_day=3 WHERE id=?', task)
    assert budget._reserve(a.engine, a.engine.me, task, 'two', 'two', now) == 'allowed'
    _insert_run(a, task, 'two')
    # A past local wall time cannot make today's durable UTC grant disappear.
    a.run("UPDATE task_runs SET created_at='2000-01-01 00:00:00' WHERE id='two'")
    assert budget._reserve(a.engine, b.engine.me, task, 'three', 'three', now) == 'allowed'
    assert budget._reserve(a.engine, b.engine.me, task, 'four', 'four', now) == 'full'


async def test_receiving_device_reserves_remotely_and_retries_without_an_extra_charge(grouped_task, monkeypatch):
    a, b, task_id = grouped_task
    def server(device):
        return SimpleNamespace(engine=device.engine, budgets=budget.BudgetRequests(), channels={},
                               home=SimpleNamespace(group=lambda: {'owner': device.owner}))
    origin, receiver = server(a), server(b)
    class Link:
        async def send(self, msg):
            if msg['t'] == 'budget_request':
                await origin.budgets.handle(origin, b.engine.me, self, msg)
            else:
                await receiver.budgets.handle(receiver, a.engine.me, self, msg)
    receiver.channels[a.engine.me] = Link()
    monkeypatch.setattr(service, '_service', receiver)
    task = SimpleNamespace(id=task_id, owner_id=b.owner, automation_budget_device=a.engine.me)
    await budget.admit(task, 'unpublished')
    await budget.admit(task, 'retry')
    _insert_run(b, task_id, 'retry')
    b.run('DELETE FROM task_runs WHERE id=?', 'retry')
    with pytest.raises(budget.BudgetFull):
        await budget.admit(task, 'new-delivery')
    receiver.channels.clear()
    with pytest.raises(budget.BudgetUnavailable):
        await budget.admit(task, 'offline')
    assert not a.one('SELECT id FROM task_runs WHERE task_id=?', task_id)


def test_replacement_waits_for_prior_grants_to_expire(grouped_task):
    a, b, task = grouped_task
    now = time.time()
    budget.handoff(a.engine, b.engine.me, now - 60)
    sync(a, b)
    removed = datetime.fromtimestamp(now - 60, UTC).isoformat()
    b.engine.put_device(a.engine.me, removed_at=removed)
    with pytest.raises(budget.BudgetUnavailable):
        budget._reserve(b.engine, b.engine.me, task, 'now', 'now', now)
    assert budget._reserve(b.engine, b.engine.me, task, 'later', 'later', now + budget.WINDOW + 2) == 'allowed'
    # Rejoining with the same device identity does not reclaim the spent slot.
    b.engine.put_device(a.engine.me, removed_at=None)
    sync(a, b)
    assert budget._reserve(a.engine, a.engine.me, task, 'new', 'new', now + budget.WINDOW + 2) == 'unavailable'
    assert budget._reserve(b.engine, a.engine.me, task, 'new', 'new', now + budget.WINDOW + 2) == 'full'


def test_legacy_agent_list_and_utc_queue_times_are_honoured(grouped_task):
    a, b, task = grouped_task
    a.run('INSERT INTO agents (id,name,owner_id,automation) VALUES (?,?,?,?)',
          'first', 'First', a.owner, '{"max_runs_per_day":1}')
    a.run("UPDATE tasks SET max_runs_per_day=NULL, assigned_agents='first::second' WHERE id=?", task)
    _insert_run(a, task, 'prior')
    a.run("UPDATE task_runs SET queued_at=created_at,created_at='2000-01-01 00:00:00' WHERE id='prior'")
    assert budget._reserve(a.engine, b.engine.me, task, 'one', 'one', time.time()) == 'full'


async def test_worker_without_sync_service_defers_grouped_admissions(grouped_task, monkeypatch):
    a, _, task_id = grouped_task
    from cognitrix.devices import identity

    monkeypatch.setattr(service, '_service', None)
    monkeypatch.setattr(identity, 'home', lambda: SimpleNamespace(group=lambda: {'owner': a.owner}))
    task = SimpleNamespace(id=task_id, owner_id=a.owner, automation_budget_device=a.engine.me)
    with pytest.raises(budget.BudgetUnavailable):
        await budget.admit(task, 'run')


async def test_paired_devices_admit_remotely_and_hand_off_before_online_removal(two, monkeypatch):
    a, b, sa, sb = two
    task_id = str(uuid4())
    a.run('INSERT INTO tasks (id,title,description,owner_id,max_runs_per_day) VALUES (?,?,?,?,?)',
          task_id, 'New mail', 'Read new mail', a.owner, 1)
    await _pair(sa, sb)
    row = await _until(lambda: b.one('SELECT automation_budget_device FROM tasks WHERE id=?', task_id))
    assert row[0] == sa.engine.me
    task = SimpleNamespace(id=task_id, owner_id=b.owner, automation_budget_device=row[0])
    monkeypatch.setattr(service, '_service', sb)
    from odbms import DBMS

    from cognitrix.tasks.repository import RunRepository

    await DBMS.initialize_async('sqlite', database=str(b.path))
    repo = RunRepository()
    run = await repo.create_queued(task_id=task_id, trigger_kind='webhook')
    await repo.request_cancel(run.id)
    with pytest.raises(budget.BudgetFull):
        await repo.create_queued(task_id=task_id, trigger_kind='wake')
    assert b.one('SELECT count(*) FROM task_runs WHERE task_id=?', task_id)[0] == 1
    assert b.one('SELECT active_run_id FROM task_run_heads WHERE id=?', task_id)[0] is None
    await sb.remove(b.owner, row[0])
    transfer = b.one('SELECT successor,ready_at FROM automation_budget_handoffs WHERE task_id=?', task_id)
    assert transfer and transfer['successor'] == sb.engine.me
    with pytest.raises(budget.BudgetUnavailable):
        await budget.admit(task, 'too-early')
    assert budget._reserve(sb.engine, sb.engine.me, task_id, 'next', 'next', max(time.time() + budget.WINDOW, transfer['ready_at']) + 2) == 'allowed'


def test_fresh_rejoin_recovers_the_previous_coordinators_fence(grouped_task):
    a, b, task = grouped_task
    budget.prepare_group(a.engine, 'original')
    budget.handoff(a.engine, b.engine.me, time.time())
    a.run('DELETE FROM automation_budget_handoffs')
    budget.prepare_group(a.engine, 'different')
    assert not a.one('SELECT id FROM automation_budget_handoffs')
    budget.prepare_group(a.engine, 'original')
    step = a.one('SELECT successor FROM automation_budget_handoffs WHERE task_id=?', task)
    assert step and step[0] == b.engine.me
