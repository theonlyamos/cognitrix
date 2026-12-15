"""The Helpers page: every swarm of a person, with workers and limits."""
import pytest


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings
    from cognitrix.swarms import service

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'overview.db'))
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path / 'data')
    (tmp_path / 'data').mkdir()
    yield tmp_path
    service._LIVE.clear()


async def _swarm(user, title, status, started, workers):
    from cognitrix.swarms.models import SwarmRun, SwarmWorker

    run = SwarmRun(user_id=user, title=title, status=status, started_at=started,
                   limits={'token_budget': 1000, 'concurrency': 2, 'max_workers': 10})
    await run.save()
    for i, (name, state, tokens) in enumerate(workers):
        await SwarmWorker(swarm_id=str(run.id), user_id=user, name=name, status=state,
                          tokens=tokens, position=i).save()
    return run


async def test_overview_lists_my_swarms_newest_first_with_counts(db):
    from cognitrix.swarms import service

    await _swarm('me', 'Old', 'done', '2026-12-01T10:00:00', [('a', 'done', 300), ('b', 'failed', 50)])
    await _swarm('me', 'Now', 'running', '2026-12-15T10:00:00',
                 [('x', 'running', 100), ('y', 'queued', 0), ('z', 'done', 40)])
    await _swarm('me', 'Draft', 'drafting', '2026-12-15T11:00:00', [('d', 'queued', 0)])
    await _swarm('other', 'Theirs', 'running', '2026-12-15T09:00:00', [('o', 'running', 5)])

    out = await service.overview('me')

    assert [r['title'] for r in out['swarms']] == ['Now', 'Old']
    now = out['swarms'][0]
    assert now['ledger']['total'] == 3 and now['ledger']['running'] == 1 and now['ledger']['queued'] == 1
    assert now['ledger']['tokens'] == 140 and now['ledger']['token_budget'] == 1000
    assert [w['name'] for w in now['workers']] == ['x', 'y', 'z']
    assert 'brief' not in now['workers'][0]
    assert out['now']['running_swarms'] == 1 and out['now']['working'] == 1 and out['now']['waiting'] == 1
    assert out['now']['tokens'] == 140
    assert out['total'] == 2
    assert out['limits']['per_person'] >= 1


async def test_overview_keeps_running_swarms_past_the_row_limit(db, monkeypatch):
    from cognitrix.swarms import service

    monkeypatch.setattr(service, 'OVERVIEW_ROWS', 2)
    await _swarm('me', 'Long running', 'running', '2026-11-01T10:00:00', [('a', 'running', 1)])
    for day in range(10, 14):
        await _swarm('me', f'Done {day}', 'done', f'2026-12-{day}T10:00:00', [('a', 'done', 1)])

    out = await service.overview('me')

    titles = [r['title'] for r in out['swarms']]
    assert 'Long running' in titles and len(titles) == 2
    assert out['total'] == 5
