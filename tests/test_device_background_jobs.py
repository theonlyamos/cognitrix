# ruff: noqa: F811 - pytest injects the imported device fixtures by name.
"""Background work on a shared install and after a device handoff."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_device_sync import _pair, _until, pair, sync, template, two  # noqa: F401


async def test_secondary_keeps_local_jobs_and_other_accounts(monkeypatch):
    from cognitrix.assistant import checkins, followups
    from cognitrix.devices import homes
    from cognitrix.memory import dream, review
    from cognitrix.models.agent import Agent
    from cognitrix.models.memory import Memory

    now = datetime(2026, 11, 16, 21, tzinfo=UTC)
    owners = ('group-owner', 'other-account')
    agents = [SimpleNamespace(owner_id=owner) for owner in owners]
    monkeypatch.setattr(homes, 'jobs_here', lambda *, owner: owner == 'other-account')
    monkeypatch.setattr(checkins, 'main_assistants', AsyncMock(return_value=list(zip(agents, owners, strict=True))))
    monkeypatch.setattr(followups, 'deliver_due', AsyncMock())
    for name in ('brief_due', 'prep_due', 'stalled_alerts'):
        monkeypatch.setattr(checkins, name, AsyncMock())
    monkeypatch.setattr(Agent, 'all', AsyncMock(return_value=agents))
    monkeypatch.setattr(Memory, 'find', AsyncMock(return_value=[SimpleNamespace(user_id=o) for o in owners]))
    monkeypatch.setattr(review, 'review_due', AsyncMock(return_value=True))
    monkeypatch.setattr(dream, 'dream_due', AsyncMock(return_value=True))
    for module in (review, dream):
        monkeypatch.setattr(module, 'start', AsyncMock())
    for module in (checkins, review, dream):
        monkeypatch.setattr(module, '_last_tick', float('-inf'))

    await checkins.proactive_tick(now)
    checkins.brief_due.assert_awaited_once_with(agents[1], owners[1], now)
    assert [call.args[1] for call in checkins.prep_due.await_args_list] == list(owners)
    assert [call.args[0] for call in checkins.stalled_alerts.await_args_list] == list(owners)
    review.start.assert_awaited_once_with(owners[1], 'night')
    dream.start.assert_awaited_once_with(owners[1], 'night')


@pytest.mark.sqlite_only
async def test_handoff_uses_synced_preferences_and_both_devices_usage(pair, monkeypatch):
    from odbms import DBMS

    from cognitrix.assistant import proactivity as p
    from cognitrix.devices import identity
    from cognitrix.memory import dream, review

    a, b = pair
    night = datetime(2026, 11, 16, 21, 45, tzinfo=UTC)
    day = '2026-11-16'
    a.run('INSERT INTO proactivity_settings (id, user_id, level, timezone, daily_tokens, last_brief_day, '
          'mail_cursor, last_review_start, last_dream_start) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
          'settings', a.owner, 'brief', 'UTC', 100, day, 'local-mail-cursor', day + ' 21:00:00', day + ' 21:02:00')
    a.run('INSERT INTO proactivity_days (id, user_id, day, tokens, alerted) VALUES (?, ?, ?, ?, ?)',
          'first', a.owner, day, 60, '["prep:call"]')
    b.run('INSERT INTO proactivity_days (id, user_id, day, tokens) VALUES (?, ?, ?, ?)',
          'second', b.owner, day, 45)
    sync(a, b)

    await DBMS.initialize_async('sqlite', database=str(b.path))
    monkeypatch.setattr(identity, 'home', lambda: SimpleNamespace(identity=lambda: SimpleNamespace(id=b.engine.me)))
    prefs = await p.get_settings(b.owner)
    assert (prefs.level, prefs.last_brief_day, prefs.mail_cursor) == ('brief', day, '')
    assert await p.over_budget(b.owner, night)
    assert await p.already_alerted(b.owner, 'prep:call', night)
    await p.bump(b.owner, 'tokens', by=5, now=night)
    sync(a, b)
    assert await p.tokens_today(b.owner, night) == 110
    assert a.one('SELECT tokens FROM proactivity_days WHERE id=?', 'first')[0] == 60
    assert a.one('SELECT tokens FROM proactivity_days WHERE id=?', 'second')[0] == 50

    await p.save_settings(b.owner, daily_tokens=0)
    assert not await review.review_due(b.owner, night)
    assert not await dream.dream_due(b.owner, night)
    tomorrow = night.replace(day=17)
    assert await review.review_due(b.owner, tomorrow)
    assert await dream.dream_due(b.owner, tomorrow)


@pytest.mark.sqlite_only
async def test_departure_pauses_default_jobs_and_preserves_other_preferences(pair):
    from odbms import DBMS

    from cognitrix.assistant import proactivity as p
    from cognitrix.memory import saved

    a, _ = pair
    await DBMS.initialize_async('sqlite', database=str(a.path))
    await p.save_settings(a.owner, quiet_start='22:15')
    await p.save_settings('another-user', level='eager')
    tables = {row[0] for row in a.run("SELECT name FROM sqlite_master WHERE type='table'")}
    p.pause_copied_jobs(a.db, a.owner, tables)
    settings = await p.get_settings(a.owner)
    memory = await saved.get_settings(a.owner)
    assert (settings.level, settings.quiet_start) == ('off', '22:15')
    assert memory.enabled and not memory.review_enabled and not memory.dream_enabled
    assert (await p.get_settings('another-user')).level == 'eager'
    assert (await saved.get_settings('another-user')).review_enabled
    assert (await p.save_settings(a.owner, level='brief')).level == 'brief'
    assert (await saved.save_settings(a.owner, review_enabled=True)).review_enabled


@pytest.mark.sqlite_only
async def test_merge_rejoin_keeps_live_group_job_preferences(two):
    a, b, sa, sb = two
    a.run("INSERT INTO proactivity_settings (id, user_id, level) VALUES ('prefs', ?, 'eager')", a.owner)
    await _pair(sa, sb)
    await _until(lambda: b.one("SELECT id FROM proactivity_settings WHERE id = 'prefs'"))
    await sb.leave(b.owner)
    assert b.one('SELECT level FROM proactivity_settings WHERE user_id=?', b.owner)[0] == 'off'
    assert not b.one('SELECT review_enabled FROM memory_settings WHERE user_id=?', b.owner)[0]

    # The group's choice changes while the copy is gone. It also creates real
    # memory preferences where the departed copy only has its automatic pause.
    a.run("UPDATE proactivity_settings SET level='brief' WHERE id='prefs'")
    a.run("INSERT INTO memory_settings (id, user_id, review_enabled, dream_enabled) "
          "VALUES ('memory-prefs', ?, 1, 1)", a.owner)
    await _pair(sa, sb)
    await _until(lambda: sb.scheduling_ready() and sa.home.identity().id in sb.channels)
    # Wait for a round-trip change from the rejoined device so an erroneous
    # outbound pause can't pass this check while it is still in transit.
    agent_id = b.add_agent('After rejoining')
    await _until(lambda: a.one('SELECT id FROM agents WHERE id=?', agent_id))
    for device in (a, b):
        assert device.one('SELECT level FROM proactivity_settings WHERE user_id=?', device.owner)[0] == 'brief'
        assert tuple(device.one('SELECT review_enabled, dream_enabled FROM memory_settings WHERE user_id=?',
                                device.owner)) == (1, 1)


@pytest.mark.sqlite_only
async def test_question_timeout_action_syncs_and_survives_pause_copied_jobs(pair):
    from odbms import DBMS

    from cognitrix.assistant import proactivity as p
    from cognitrix.devices import tables as device_tables

    a, b = pair
    rule = device_tables.rule('proactivity_settings')
    assert rule is not None
    assert 'question_timeout_action' not in rule.skipped_columns()

    await DBMS.initialize_async('sqlite', database=str(a.path))
    await p.save_settings(a.owner, level='eager', question_timeout_action='wait')
    sync(a, b)

    await DBMS.initialize_async('sqlite', database=str(b.path))
    assert (await p.get_settings(b.owner)).question_timeout_action == 'wait'
    assert await p.question_timeout_action_for(b.owner) == 'wait'

    tables = {row[0] for row in b.run("SELECT name FROM sqlite_master WHERE type='table'")}
    p.pause_copied_jobs(b.db, b.owner, tables)
    paused = await p.get_settings(b.owner)
    assert paused.level == 'off'
    assert paused.question_timeout_action == 'wait'
    assert await p.question_timeout_action_for(b.owner) == 'wait'
