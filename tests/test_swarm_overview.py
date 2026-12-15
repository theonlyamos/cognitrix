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


def _live(service, run, user, **parts):
    live = service._Live(swarm_id=str(run.id), user_key=user)
    for key, value in parts.items():
        setattr(live, key, value)
    service._LIVE[str(run.id)] = live
    return live


async def _workers(run):
    from cognitrix.swarms import service

    return {w.name: w for w in await service.workers_of(str(run.id))}


async def test_overview_lists_planned_starting_and_reviewing(db):
    from cognitrix.swarms import service

    await _swarm('me', 'Plan', 'planned', '', [('p', 'queued', 0)])
    await _swarm('me', 'Starting', 'starting', '2026-12-15T12:00:00', [('s', 'queued', 0)])
    await _swarm('me', 'Checked', 'running', '2026-12-15T11:00:00',
                 [('r', 'reviewing', 10), ('q', 'running', 5)])

    out = await service.overview('me')

    by_title = {r['title']: r for r in out['swarms']}
    assert set(by_title) == {'Plan', 'Starting', 'Checked'}
    assert by_title['Starting']['status'] == 'starting'
    assert by_title['Checked']['ledger']['reviewing'] == 1
    assert out['now']['planned_swarms'] == 1 and out['now']['running_swarms'] == 1
    # Not running here (no live state): what the database says is running, not being reviewed.
    assert out['now']['working'] == 1 and out['now']['waiting'] == 0
    assert out['total'] == 3


async def test_overview_orders_a_plan_without_a_start_by_when_it_was_written(db):
    from cognitrix.swarms import service

    await _swarm('me', 'Earlier', 'done', '2000-01-01T00:00:00', [])
    await _swarm('me', 'Plan', 'planned', '', [])

    out = await service.overview('me')

    assert [r['title'] for r in out['swarms']] == ['Plan', 'Earlier']


async def test_overview_live_overlay_and_slots_as_per_person_counts_them(db):
    from types import SimpleNamespace

    from cognitrix.swarms import service

    run = await _swarm('me', 'Now', 'running', '2026-12-15T10:00:00',
                       [('x', 'running', 100), ('y', 'queued', 0), ('z', 'queued', 0), ('r', 'reviewing', 0)])
    step = SimpleNamespace(running=True, events=[{'type': 'tool', 'tool_name': 'Bash'}, {'type': 'text'}])
    # y's turn is being started: its task exists, the database still says queued.
    # r is being reviewed inside its worker task.
    _live(service, run, 'me', runs={'x': step}, tasks={'y': object(), 'r': object()},
          raw={'x': 900}, spent={'x': 950}, cost={'x': 0.5})

    out = await service.overview('me')

    row = out['swarms'][0]
    dots = {w['name']: w for w in row['workers']}
    assert dots['x']['last_step'] == 'Bash' and dots['y']['last_step'] == ''
    assert row['ledger']['tokens'] == 900 and row['ledger']['cost'] == 0.5
    assert out['now']['tokens'] == 900 and out['now']['cost'] == 0.5
    assert out['now']['working'] == service.running_workers('me') == 3
    assert out['now']['waiting'] == 1  # only z: y is already taking a slot


async def test_overview_only_counts_the_live_state_of_this_person(db):
    from cognitrix.swarms import service

    mine = await _swarm('me', 'Mine', 'running', '2026-12-15T10:00:00', [('a', 'running', 1)])
    theirs = await _swarm('other', 'Theirs', 'running', '2026-12-15T10:00:00', [('b', 'running', 1)])
    _live(service, mine, 'me', tasks={'a': object()})
    _live(service, theirs, 'other', tasks={'b': object(), 'c': object()})

    out = await service.overview('me')

    assert [r['title'] for r in out['swarms']] == ['Mine']
    assert out['now']['working'] == 1


async def test_overview_orders_workers_by_position(db):
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun, SwarmWorker

    run = SwarmRun(user_id='me', title='Mixed', status='done', started_at='2026-12-15T10:00:00')
    await run.save()
    for name, position in (('third', 2), ('first', 0), ('second', 1)):
        await SwarmWorker(swarm_id=str(run.id), user_id='me', name=name, status='done', position=position).save()

    out = await service.overview('me')

    assert [w['name'] for w in out['swarms'][0]['workers']] == ['first', 'second', 'third']


async def test_overview_shows_every_active_swarm_when_they_fill_the_rows(db, monkeypatch):
    from cognitrix.swarms import service

    monkeypatch.setattr(service, 'OVERVIEW_ROWS', 2)
    for day in range(10, 13):
        await _swarm('me', f'Run {day}', 'running', f'2026-12-{day}T10:00:00', [(f'w{day}', 'queued', 0)])
    await _swarm('me', 'Done', 'done', '2026-12-14T10:00:00', [('d', 'done', 1)])

    out = await service.overview('me')

    assert [r['title'] for r in out['swarms']] == ['Run 12', 'Run 11', 'Run 10']
    assert all(r['workers'] for r in out['swarms'])
    assert out['total'] == 4 and out['now']['waiting'] == 3


async def test_overview_reads_workers_of_shown_swarms_only(db, monkeypatch):
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmWorker

    monkeypatch.setattr(service, 'OVERVIEW_ROWS', 1)
    monkeypatch.setattr(service, '_IN_BATCH', 1)
    shown = await _swarm('me', 'New', 'done', '2026-12-15T10:00:00', [('a', 'done', 1)])
    await _swarm('me', 'Old', 'done', '2026-12-01T10:00:00', [('b', 'done', 1)])
    reads = []
    real = SwarmWorker.find

    async def find(conditions=None, **kwargs):
        reads.append(conditions)
        return await real(conditions, **kwargs)

    monkeypatch.setattr(SwarmWorker, 'find', find)

    out = await service.overview('me')

    assert [r['title'] for r in out['swarms']] == ['New'] and out['total'] == 2
    assert reads == [{'user_id': 'me', 'swarm_id': {'$in': [str(shown.id)]}}]


async def test_overview_of_someone_with_no_swarms(db):
    from cognitrix.swarms import service

    out = await service.overview('nobody')

    assert out['swarms'] == [] and out['total'] == 0
    assert out['now'] == {'running_swarms': 0, 'planned_swarms': 0, 'working': 0, 'waiting': 0,
                          'tokens': 0, 'cost': 0}


async def test_stalled_shows_only_while_running_and_clears_when_a_worker_ends(db):
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmWorker

    run = await _swarm('me', 'Now', 'running', '2026-12-15T10:00:00',
                       [('run', 'running', 0), ('rev', 'reviewing', 0), ('end', 'running', 0)])
    for worker in (await _workers(run)).values():
        await SwarmWorker.update_one({'id': worker.id}, {'stalled': True})
    workers = await _workers(run)

    await service._end_worker(workers['end'], 'done')
    assert workers['end'].stalled is False
    workers = await _workers(run)
    assert workers['end'].stalled is False

    out = await service.overview('me')
    dots = {w['name']: w['stalled'] for w in out['swarms'][0]['workers']}
    assert dots == {'run': True, 'rev': False, 'end': False}
    # The swarm page (public_worker) says the same as the Helpers page.
    assert {n: service.public_worker(w)['stalled'] for n, w in workers.items()} == dots


async def test_stop_swarm_while_starting_says_try_again(db):
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun

    run = await _swarm('me', 'Starting', 'starting', '', [('a', 'queued', 0)])

    with pytest.raises(service.SwarmError) as caught:
        await service.stop_swarm('me', str(run.id))

    assert caught.value.code == 'swarm_starting'
    assert (await SwarmRun.get(str(run.id))).status == 'starting'


async def test_overview_route_needs_a_session_and_lists_only_mine(db):
    from types import SimpleNamespace

    from httpx import ASGITransport, AsyncClient

    from cognitrix.api.main import app
    from cognitrix.common.security import AuthContext, jwt_only

    await _swarm('me', 'Mine', 'running', '2026-12-15T10:00:00', [('a', 'running', 1)])
    await _swarm('other', 'Theirs', 'running', '2026-12-15T10:00:00', [('b', 'running', 1)])
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.get('/api/v1/swarms/overview')).status_code == 401
        app.dependency_overrides[jwt_only] = lambda: AuthContext(user=SimpleNamespace(id='me', email=''))
        try:
            res = await client.get('/api/v1/swarms/overview')
        finally:
            app.dependency_overrides.pop(jwt_only, None)

    # Matched before /{swarm_id}: an overview, not "Swarm not found".
    assert res.status_code == 200, res.text
    body = res.json()
    assert [r['title'] for r in body['swarms']] == ['Mine'] and body['total'] == 1
    assert set(body) == {'swarms', 'total', 'now', 'limits'}


async def test_stop_route_while_starting_is_a_bad_request(db):
    from types import SimpleNamespace

    from httpx import ASGITransport, AsyncClient

    from cognitrix.api.main import app
    from cognitrix.common.security import AuthContext, jwt_only

    run = await _swarm('me', 'Starting', 'starting', '', [])
    app.dependency_overrides[jwt_only] = lambda: AuthContext(user=SimpleNamespace(id='me', email=''))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            res = await client.post(f'/api/v1/swarms/{run.id}/stop')
    finally:
        app.dependency_overrides.pop(jwt_only, None)

    assert res.status_code == 400 and 'still starting' in res.json()['detail']
