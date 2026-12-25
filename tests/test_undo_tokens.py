"""Tests for PR 1.2 Backend: AppControlUndo store, /api/v1/app-control/undo/* API,
ui_action bus, ToolOutcome extensions, code_mode aggregation, and Set Theme upgrade.
"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import contextmanager

import pytest
from httpx import ASGITransport, AsyncClient


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'undo_tokens.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    yield


async def _user(name: str, email: str, *, role: str | None = None):
    from cognitrix.models import User

    kwargs = {'name': name, 'email': email, 'password': 'x' * 20}
    if role is not None:
        kwargs['role'] = role
    await User(**kwargs).save()
    return await User.find_one({'email': email})


@contextmanager
def _as(user=None, **kw):
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    token = set_execution_context(ToolExecutionContext(user_id=str(user.id) if user else None, **kw))
    try:
        yield
    finally:
        reset_execution_context(token)


@contextmanager
def _auth_override(user):
    from cognitrix.api.main import app
    from cognitrix.common.security import AuthContext, jwt_only

    app.dependency_overrides[jwt_only] = lambda: AuthContext(user=user)
    try:
        yield app
    finally:
        app.dependency_overrides.pop(jwt_only, None)


async def _set_theme(**params):
    from cognitrix.tools.base import ToolManager

    tool = ToolManager.get_by_name('set_theme')
    return await tool.run(**params)


# --- Set Theme upgrade & Theme Undo happy paths ------------------------------


async def test_set_theme_records_undo_emits_ui_action_and_keeps_legacy_line(db):
    from cognitrix import themes
    from cognitrix.app_control.models import ChangeNoticePayload
    from cognitrix.safety.approval_gate import web_turn_ctx

    amy = await _user('Amy', 'amy@example.com')
    emitted: list[dict] = []

    async def capture(event: dict):
        emitted.append(event)

    wt_token = web_turn_ctx.set({'emit': capture, 'session_id': 'sess-1', 'origin': 'web'})
    try:
        with _as(amy, session_id='sess-1'):
            res = await _set_theme(action='apply', theme='tokyo night', mode='dark')
    finally:
        web_turn_ctx.reset(wt_token)

    outcome = res.outcome
    assert outcome is not None
    assert outcome.text.startswith('Theme changed: Tokyo Night')
    previous = json.loads(outcome.text.split('Previous: ', 1)[1].split('\n', 1)[0])
    assert previous == {'mode': '', 'light': 'signal', 'dark': 'signal'}

    # Structured undo & notices match ChangeNoticePayload wire contract
    assert outcome.undo is not None
    assert outcome.notices == [outcome.undo]
    parsed = ChangeNoticePayload.model_validate(outcome.undo)
    assert parsed.undo_id.startswith('und_')
    assert parsed.category == 'theme'
    assert parsed.state == 'applied'
    assert parsed.stage_link is not None
    assert parsed.stage_link.route == '/settings/appearance'

    # Live refresh_store(['theme']) was emitted on the ui_action bus
    assert len(emitted) == 1
    ev = emitted[0]
    assert ev['type'] == 'ui_action'
    assert ev['action'] == 'refresh_store'
    assert ev['action_id'].startswith('uia_')
    assert ev['seq'] == 1
    assert ev['payload'] == {'stores': ['theme']}
    assert ev['undo_id'] == parsed.undo_id
    assert ev['session_id'] == 'sess-1'
    assert ev['ephemeral'] is False

    # Executing undo via HTTP API restores previous theme state
    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            resp = await client.post(f'/api/v1/app-control/undo/{parsed.undo_id}')
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body == {
                'status': 'undone',
                'undone': True,
                'already_undone': False,
                'undo_id': parsed.undo_id,
                'label': parsed.label,
                'refresh_stores': ['theme'],
                'ui_actions': [],
            }

            # Repeat undo by same owner returns idempotent 200 already_undone with refresh metadata
            again = await client.post(f'/api/v1/app-control/undo/{parsed.undo_id}')
            assert again.status_code == 200, again.text
            assert again.json() == {
                'status': 'already_undone',
                'undone': True,
                'already_undone': True,
                'undo_id': parsed.undo_id,
                'label': parsed.label,
                'refresh_stores': ['theme'],
                'ui_actions': [],
            }

    state = themes.project(await themes.get_settings(str(amy.id)))
    assert (state['mode'], state['light'], state['dark']) == ('', 'signal', 'signal')


async def test_theme_undo_create_overwrite_mode_and_artwork(db):
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    uid = str(amy.id)

    with _as(amy):
        # 1. Create a new custom theme -> undo removes it and restores Signal
        created = (await _set_theme(
            action='create', name='Forest',
            dark_background='#0f1a14', dark_text='#e0f0e6', dark_accent='#5ad17a',
        )).outcome
        assert themes.project(await themes.get_settings(uid))['dark'] == 'forest'

    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            r = await client.post(f'/api/v1/app-control/undo/{created.undo["undo_id"]}')
            assert r.status_code == 200, r.text
            state = themes.project(await themes.get_settings(uid))
            assert state['themes'] == []
            assert state['dark'] == 'signal'

    # 2. Create, add artwork override, overwrite theme -> undo restores original theme & artwork override
    with _as(amy):
        await _set_theme(
            action='create', name='Forest',
            dark_background='#0f1a14', dark_text='#e0f0e6', dark_accent='#5ad17a',
        )
        art_res = (await _set_theme(action='artwork', artwork='blueprint', theme='forest')).outcome
        assert themes.project(await themes.get_settings(uid))['artwork']['forest'] == {'id': 'blueprint'}

        overwrote = (await _set_theme(
            action='create', name='Forest',
            dark_background='#0f1a14', dark_text='#e0f0e6', dark_accent='#ff0000', artwork='none',
        )).outcome
        assert themes.project(await themes.get_settings(uid))['themes'][0]['dark']['accent'] == '#ff0000'

    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            r = await client.post(f'/api/v1/app-control/undo/{overwrote.undo["undo_id"]}')
            assert r.status_code == 200, r.text
            state = themes.project(await themes.get_settings(uid))
            assert state['themes'][0]['dark']['accent'] == '#5ad17a'
            assert state['artwork']['forest'] == {'id': 'blueprint'}

            # Now undo the artwork override itself -> restores to theme default (no override)
            r2 = await client.post(f'/api/v1/app-control/undo/{art_res.undo["undo_id"]}')
            assert r2.status_code == 200, r2.text
            state2 = themes.project(await themes.get_settings(uid))
            assert 'forest' not in state2['artwork']

    # 3. Mode switch -> undo restores previous mode
    with _as(amy):
        mode_res = (await _set_theme(action='mode', mode='light')).outcome
        assert themes.project(await themes.get_settings(uid))['mode'] == 'light'

    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            r = await client.post(f'/api/v1/app-control/undo/{mode_res.undo["undo_id"]}')
            assert r.status_code == 200, r.text
            assert themes.project(await themes.get_settings(uid))['mode'] == 'dark'


# --- 409 stale_undo + force=True, 410 expired, 404 foreign/unknown, 403 admin ---


async def test_undo_stale_conflict_and_force_override(db):
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    uid = str(amy.id)

    with _as(amy):
        res = (await _set_theme(action='apply', theme='nord', mode='dark')).outcome
    undo_id = res.undo['undo_id']

    # External edit drifts state away from after_hash
    await themes.set_selection(uid, mode='light')

    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            conflict = await client.post(f'/api/v1/app-control/undo/{undo_id}')
            assert conflict.status_code == 409, conflict.text
            detail = conflict.json()['detail']
            assert detail['code'] == 'stale_undo'
            assert detail['message'] == 'Changed since then — review before reverting.'
            assert detail['current']['mode'] == 'light'
            assert detail['saved_before'] == {'mode': '', 'light': 'signal', 'dark': 'signal'}
            assert detail['stage_link']['route'] == '/settings/appearance'

            # Forced undo overrides drift and reverts cleanly
            forced = await client.post(f'/api/v1/app-control/undo/{undo_id}', json={'force': True})
            assert forced.status_code == 200, forced.text
            assert forced.json()['status'] == 'undone'

    state = themes.project(await themes.get_settings(uid))
    assert (state['mode'], state['light'], state['dark']) == ('', 'signal', 'signal')


async def test_undo_expired_returns_410(db):
    from cognitrix.app_control.undo import record_undo

    amy = await _user('Amy', 'amy@example.com')
    row = await record_undo(
        user_id=str(amy.id),
        target_kind='theme',
        label='Old theme change',
        before={'mode': '', 'light': 'signal', 'dark': 'signal'},
        after={'mode': 'dark', 'light': 'nord', 'dark': 'nord'},
        now=time.time() - 3600,
        ttl_seconds=60,
    )

    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            resp = await client.post(f'/api/v1/app-control/undo/{row.id}')
            assert resp.status_code == 410, resp.text
            assert resp.json()['detail'] == {
                'message': 'This undo window has expired.',
                'code': 'expired',
            }


async def test_undo_foreign_and_unknown_return_404(db):
    from cognitrix.app_control.undo import AppControlUndo

    amy = await _user('Amy', 'amy@example.com')
    bob = await _user('Bob', 'bob@example.com')

    with _as(amy):
        res = (await _set_theme(action='apply', theme='nord', mode='dark')).outcome
    undo_id = res.undo['undo_id']

    with _auth_override(bob) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            foreign = await client.post(f'/api/v1/app-control/undo/{undo_id}')
            assert foreign.status_code == 404
            assert foreign.json()['detail'] == 'Undo record not found.'

            missing = await client.post('/api/v1/app-control/undo/und_doesnotexist00')
            assert missing.status_code == 404
            assert missing.json()['detail'] == 'Undo record not found.'

    # Amy's record is untouched
    still = await AppControlUndo.get(undo_id)
    assert still is not None and still.status == 'pending'


async def test_undo_requires_admin_returns_403_when_revoked(db):
    from cognitrix.app_control import undo as undo_store
    from cognitrix.models import User

    admin = await _user('Admin', 'admin@example.com', role='admin')
    member = await _user('Member', 'member@example.com', role='admin')
    restored = []

    async def dummy_restore(rec):
        restored.append(rec.id)
        return {'refresh_stores': ['app_settings']}

    undo_store.register_restorer('test_admin_setting', dummy_restore)
    try:
        row = await undo_store.record_undo(
            user_id=str(member.id),
            target_kind='test_admin_setting',
            label='Changed server setting',
            before={'val': 1},
            after={'val': 2},
            requires_admin=True,
        )

        # Revoke admin role before undo
        await User.update_one({'id': member.id}, {'role': 'member'})
        revoked = await User.get(member.id)

        with _auth_override(revoked) as app:
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                denied = await client.post(f'/api/v1/app-control/undo/{row.id}')
                assert denied.status_code == 403, denied.text
                assert denied.json()['detail'] == 'Admin access is required to undo this change.'
                assert restored == []

        # Re-grant admin -> undo succeeds
        await User.update_one({'id': member.id}, {'role': 'admin'})
        regranted = await User.get(member.id)
        with _auth_override(regranted) as app:
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                ok = await client.post(f'/api/v1/app-control/undo/{row.id}')
                assert ok.status_code == 200, ok.text
                assert ok.json()['status'] == 'undone'
                assert restored == [row.id]
    finally:
        undo_store.unregister_restorer('test_admin_setting')
        assert admin is not None


# --- Concurrency race, rollback on failure, audit log ------------------------


async def test_concurrent_double_click_runs_restorer_exactly_once(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    calls = 0

    async def slow_restore(rec):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {'refresh_stores': ['app_settings']}

    undo_store.register_restorer('test_race', slow_restore)
    try:
        row = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='test_race',
            label='Race test',
            before={'v': 1},
            after={'v': 2},
        )
        results = await asyncio.gather(
            *(undo_store.execute_undo(row.id, user_id=str(amy.id)) for _ in range(5)),
            return_exceptions=True,
        )
        fresh = [r for r in results if isinstance(r, dict) and r.get('status') == 'undone']
        in_prog = [r for r in results if isinstance(r, undo_store.UndoInProgress)]
        assert calls == 1
        assert len(fresh) == 1 and fresh[0]['already_undone'] is False
        assert len(in_prog) == 4

        # Once finalized to 'undone', subsequent repeat returns idempotent already_undone
        # with the completed restorer's refresh_stores, without running slow_restore again.
        after = await undo_store.execute_undo(row.id, user_id=str(amy.id))
        assert after['status'] == 'already_undone'
        assert after['already_undone'] is True
        assert after['refresh_stores'] == ['app_settings']
        assert calls == 1
    finally:
        undo_store.unregister_restorer('test_race')


async def test_already_undone_returns_refresh_metadata_without_rerunning_restorer(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    calls = 0

    async def custom_restore(_rec):
        nonlocal calls
        calls += 1
        return {
            'refresh_stores': ['theme', 'app_settings'],
            'ui_actions': [{'action': 'set_ui', 'payload': {'key': 'density', 'value': 'cozy'}}],
        }

    undo_store.register_restorer('test_idempotent_meta', custom_restore)
    try:
        row = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='test_idempotent_meta',
            label='Changed density',
            before={'density': 'cozy'},
            after={'density': 'compact'},
        )
        first = await undo_store.execute_undo(row.id, user_id=str(amy.id))
        assert first['status'] == 'undone'
        assert first['refresh_stores'] == ['theme', 'app_settings']
        assert first['ui_actions'] == [{'action': 'set_ui', 'payload': {'key': 'density', 'value': 'cozy'}}]
        assert calls == 1

        # Simulate retry after dropped response: must return the same refresh metadata
        # without re-running the restorer.
        retry = await undo_store.execute_undo(row.id, user_id=str(amy.id))
        assert retry == {
            'status': 'already_undone',
            'undone': True,
            'already_undone': True,
            'undo_id': row.id,
            'label': 'Changed density',
            'refresh_stores': ['theme', 'app_settings'],
            'ui_actions': [{'action': 'set_ui', 'payload': {'key': 'density', 'value': 'cozy'}}],
        }
        assert calls == 1

        # Legacy/pre-existing undone theme row with empty result_json falls back to
        # the target_kind's registered refresh_stores.
        legacy = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='theme',
            label='Legacy undone theme',
            before={'mode': ''},
            after={'mode': 'dark'},
        )
        await undo_store.AppControlUndo.update_one(
            {'id': str(legacy.id), 'user_id': str(amy.id)},
            {'status': 'undone', 'undone_at': '2026-12-25T17:00:00Z'},
        )
        legacy_retry = await undo_store.execute_undo(legacy.id, user_id=str(amy.id))
        assert legacy_retry['status'] == 'already_undone'
        assert legacy_retry['refresh_stores'] == ['theme']
        assert legacy_retry['ui_actions'] == []
    finally:
        undo_store.unregister_restorer('test_idempotent_meta')


async def test_concurrent_in_flight_undo_returns_409_undo_in_progress(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    started = asyncio.Event()
    release = asyncio.Event()

    async def gated_restore(_rec):
        started.set()
        await release.wait()
        return {'refresh_stores': ['app_settings']}

    undo_store.register_restorer('test_in_flight', gated_restore)
    try:
        row = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='test_in_flight',
            label='In-flight test',
            before={'v': 1},
            after={'v': 2},
        )
        with _auth_override(amy) as app:
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                first_task = asyncio.create_task(client.post(f'/api/v1/app-control/undo/{row.id}'))
                await asyncio.wait_for(started.wait(), timeout=2.0)

                mid_row = await undo_store.AppControlUndo.get(row.id)
                assert mid_row is not None and mid_row.status == 'undoing' and mid_row.undone_at is None
                # batch_status treats in-flight 'undoing' as 'applied' until finalized.
                assert await undo_store.batch_status(str(amy.id), [row.id]) == {row.id: 'applied'}

                second = await client.post(f'/api/v1/app-control/undo/{row.id}')
                assert second.status_code == 409, second.text
                assert second.json()['detail']['code'] == 'undo_in_progress'

                release.set()
                first = await first_task
                assert first.status_code == 200, first.text
                assert first.json()['status'] == 'undone'

                third = await client.post(f'/api/v1/app-control/undo/{row.id}')
                assert third.status_code == 200, third.text
                assert third.json()['status'] == 'already_undone'
    finally:
        release.set()
        undo_store.unregister_restorer('test_in_flight')


async def test_concurrent_theme_mutation_between_read_and_restore_triggers_cas_conflict(db, monkeypatch):
    from cognitrix import themes
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    uid = str(amy.id)

    with _as(amy):
        res = (await _set_theme(action='apply', theme='nord', mode='dark')).outcome
    undo_id = res.undo['undo_id']

    real_restore_snapshot = themes.restore_snapshot
    interleaved = False

    async def racing_restore_snapshot(user_id, before, *, expected_version=None):
        nonlocal interleaved
        if not interleaved and expected_version is not None:
            interleaved = True
            # Another tab mutates theme_settings AFTER drift read & claim, BEFORE write!
            await themes.set_selection(user_id, mode='light')
        return await real_restore_snapshot(user_id, before, expected_version=expected_version)

    monkeypatch.setattr(themes, 'restore_snapshot', racing_restore_snapshot)

    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            conflict = await client.post(f'/api/v1/app-control/undo/{undo_id}')
            assert conflict.status_code == 409, conflict.text
            detail = conflict.json()['detail']
            assert detail['code'] == 'stale_undo'
            assert detail['current']['mode'] == 'light'
            assert detail['saved_before'] == {'mode': '', 'light': 'signal', 'dark': 'signal'}

            # Claim must have rolled back to 'pending' so the user can still retry with force=True.
            rolled_back = await undo_store.AppControlUndo.get(undo_id)
            assert rolled_back is not None
            assert rolled_back.status == 'pending'
            assert rolled_back.undone_at is None
            # Concurrent edit was preserved untouched.
            assert themes.project(await themes.get_settings(uid))['mode'] == 'light'

            # force=True passes expected_version=None and succeeds unconditionally.
            forced = await client.post(f'/api/v1/app-control/undo/{undo_id}', json={'force': True})
            assert forced.status_code == 200, forced.text
            assert forced.json()['status'] == 'undone'

    state = themes.project(await themes.get_settings(uid))
    assert (state['mode'], state['light'], state['dark']) == ('', 'signal', 'signal')


async def test_batch_status_uses_single_query_not_n_plus_one(db, monkeypatch):
    from cognitrix.app_control import undo as undo_store
    from cognitrix.db import sql

    amy = await _user('Amy', 'amy@example.com')
    bob = await _user('Bob', 'bob@example.com')

    ids: list[str] = []
    expected: dict[str, str] = {}
    for i in range(6):
        r = await undo_store.record_undo(
            user_id=str(amy.id), target_kind='theme', label=f'A{i}',
            before={'i': i}, after={'i': i + 1},
        )
        ids.append(r.id)
        expected[r.id] = 'applied'
    expired = await undo_store.record_undo(
        user_id=str(amy.id), target_kind='theme', label='Expired',
        before={'i': 9}, after={'i': 10}, now=time.time() - 5000, ttl_seconds=60,
    )
    ids.append(expired.id)
    expected[expired.id] = 'expired'
    foreign = await undo_store.record_undo(
        user_id=str(bob.id), target_kind='theme', label='Bob',
        before={'i': 1}, after={'i': 2},
    )
    ids.extend([foreign.id, 'und_nonexistent00'])

    get_calls = 0
    fetch_calls = 0
    find_calls = 0
    orig_get = undo_store.AppControlUndo.get
    orig_fetch = sql.fetch
    orig_find = undo_store.AppControlUndo.find

    async def spy_get(*args, **kwargs):
        nonlocal get_calls
        get_calls += 1
        return await orig_get(*args, **kwargs)

    async def spy_fetch(*args, **kwargs):
        nonlocal fetch_calls
        fetch_calls += 1
        return await orig_fetch(*args, **kwargs)

    async def spy_find(*args, **kwargs):
        nonlocal find_calls
        find_calls += 1
        return await orig_find(*args, **kwargs)

    monkeypatch.setattr(undo_store.AppControlUndo, 'get', classmethod(lambda cls, *a, **kw: spy_get(*a, **kw)))
    monkeypatch.setattr(undo_store.AppControlUndo, 'find', classmethod(lambda cls, *a, **kw: spy_find(*a, **kw)))
    monkeypatch.setattr(sql, 'fetch', spy_fetch)

    result = await undo_store.batch_status(str(amy.id), ids)
    assert result == expected
    assert get_calls == 0
    if sql.backend() in sql.SQL_BACKENDS:
        assert fetch_calls == 1
        assert find_calls == 0
    else:
        assert find_calls == 1
        assert fetch_calls == 0


async def test_failed_restorer_rolls_back_claim_for_retry(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    attempts = 0

    async def flaky_restore(rec):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError('transient failure')
        return {'refresh_stores': ['theme']}

    undo_store.register_restorer('test_flaky', flaky_restore)
    try:
        row = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='test_flaky',
            label='Flaky setting',
            before={'a': 1},
            after={'a': 2},
        )
        with pytest.raises(RuntimeError, match='transient failure'):
            await undo_store.execute_undo(row.id, user_id=str(amy.id))

        reloaded = await undo_store.AppControlUndo.get(row.id)
        assert reloaded is not None and reloaded.status == 'pending' and reloaded.undone_at is None

        retry = await undo_store.execute_undo(row.id, user_id=str(amy.id))
        assert retry['status'] == 'undone'
        assert attempts == 2
    finally:
        undo_store.unregister_restorer('test_flaky')


async def test_cancelled_restorer_rolls_back_uncommitted_claim_for_retry(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    state = {'val': 'after'}
    started = asyncio.Event()
    gate = asyncio.Event()
    attempts = 0

    async def reader(rec):
        return dict(state)

    async def slow_restore(rec):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            started.set()
            await gate.wait()
        state['val'] = rec.before_data()['val']
        return {'refresh_stores': ['app_settings']}

    undo_store.register_restorer(
        'test_cancel_uncommitted',
        slow_restore,
        reader,
        refresh_stores=('app_settings',),
    )
    try:
        row = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='test_cancel_uncommitted',
            label='Cancel before commit',
            before={'val': 'before'},
            after={'val': 'after'},
        )
        task = asyncio.create_task(undo_store.execute_undo(row.id, user_id=str(amy.id)))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        reloaded = await undo_store.AppControlUndo.get(row.id)
        assert reloaded is not None and reloaded.status == 'pending' and reloaded.claimed_at_ts == 0.0

        retry = await undo_store.execute_undo(row.id, user_id=str(amy.id))
        assert retry['status'] == 'undone'
        assert retry['refresh_stores'] == ['app_settings']
        assert state == {'val': 'before'}
        assert attempts == 2
    finally:
        undo_store.unregister_restorer('test_cancel_uncommitted')


async def test_cancelled_restorer_after_commit_finalizes_claim(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    state = {'val': 'after'}
    committed = asyncio.Event()
    gate = asyncio.Event()
    attempts = 0

    async def reader(rec):
        return dict(state)

    async def commit_then_hang(rec):
        nonlocal attempts
        attempts += 1
        state['val'] = rec.before_data()['val']
        committed.set()
        await gate.wait()
        return {'refresh_stores': ['app_settings']}

    undo_store.register_restorer(
        'test_cancel_committed',
        commit_then_hang,
        reader,
        refresh_stores=('app_settings',),
    )
    try:
        row = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='test_cancel_committed',
            label='Cancel after commit',
            before={'val': 'before'},
            after={'val': 'after'},
        )
        task = asyncio.create_task(undo_store.execute_undo(row.id, user_id=str(amy.id)))
        await committed.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        reloaded = await undo_store.AppControlUndo.get(row.id)
        assert reloaded is not None and reloaded.status == 'undone'

        retry = await undo_store.execute_undo(row.id, user_id=str(amy.id))
        assert retry['status'] == 'already_undone'
        assert retry['refresh_stores'] == ['app_settings']
        assert attempts == 1
    finally:
        undo_store.unregister_restorer('test_cancel_committed')


async def test_stale_undoing_claim_recovers_and_expires_after_crash(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    state = {'val': 'after'}
    attempts = 0

    async def reader(rec):
        return dict(state)

    async def restore(rec):
        nonlocal attempts
        attempts += 1
        state['val'] = rec.before_data()['val']
        return {'refresh_stores': ['app_settings']}

    undo_store.register_restorer('test_stale_claim', restore, reader, refresh_stores=('app_settings',))
    try:
        base_ts = 1_700_000_000.0
        row = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='test_stale_claim',
            label='Crash recovery',
            before={'val': 'before'},
            after={'val': 'after'},
            now=base_ts,
        )
        # Simulate a process hard-crash leaving the row in 'undoing'.
        await undo_store.AppControlUndo.update_one(
            {'id': row.id, 'user_id': str(amy.id)},
            {'status': 'undoing', 'claimed_at_ts': base_ts + 5.0},
        )
        # Within lease window -> still reported as in-progress.
        with pytest.raises(undo_store.UndoInProgress):
            await undo_store.execute_undo(row.id, user_id=str(amy.id), now=base_ts + 10.0)

        # Past lease window -> re-claims and succeeds.
        res = await undo_store.execute_undo(
            row.id,
            user_id=str(amy.id),
            now=base_ts + 5.0 + undo_store.UNDO_CLAIM_LEASE_SECONDS + 1.0,
        )
        assert res['status'] == 'undone'
        assert state == {'val': 'before'}
        assert attempts == 1

        # Abandoned 'undoing' row also expires once both lease and TTL pass (when uncommitted).
        state['val'] = 'after'
        row2 = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='test_stale_claim',
            label='Crash then expire',
            before={'val': 'before'},
            after={'val': 'after'},
            ttl_seconds=60,
            now=base_ts,
        )
        await undo_store.AppControlUndo.update_one(
            {'id': row2.id, 'user_id': str(amy.id)},
            {'status': 'undoing', 'claimed_at_ts': base_ts + 5.0},
        )
        after_ttl = base_ts + 120.0
        statuses = await undo_store.batch_status(str(amy.id), [row2.id], now=after_ttl)
        assert statuses == {row2.id: 'expired'}
        with pytest.raises(undo_store.UndoExpired):
            await undo_store.execute_undo(row2.id, user_id=str(amy.id), now=after_ttl)
    finally:
        undo_store.unregister_restorer('test_stale_claim')


async def test_undo_writes_audit_event(db):
    from cognitrix import audit

    amy = await _user('Amy', 'amy@example.com')
    with _as(amy, session_id='sess-audit'):
        res = (await _set_theme(action='apply', theme='nord')).outcome

    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            r = await client.post(f'/api/v1/app-control/undo/{res.undo["undo_id"]}')
            assert r.status_code == 200

    await audit.flush()
    events = await audit.AuditEvent.find({'user_id': str(amy.id), 'kind': 'settings'})
    assert any(ev.action.startswith('Undid: Theme: Nord') and ev.outcome == 'ok' for ev in events)


# --- Batch status, GET /undo, pruning, secret redaction, people_removal ------


async def test_batch_status_and_list_pending(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    bob = await _user('Bob', 'bob@example.com')

    applied = await undo_store.record_undo(
        user_id=str(amy.id), session_id='s1', target_kind='theme',
        label='Applied 1', before={'mode': ''}, after={'mode': 'dark'},
    )
    applied_s2 = await undo_store.record_undo(
        user_id=str(amy.id), session_id='s2', target_kind='theme',
        label='Applied 2', before={'mode': ''}, after={'mode': 'light'},
    )
    undone_row = await undo_store.record_undo(
        user_id=str(amy.id), session_id='s1', target_kind='theme',
        label='Undone', before={'mode': '', 'light': 'signal', 'dark': 'signal'},
        after={'mode': '', 'light': 'signal', 'dark': 'signal'},
    )
    await undo_store.execute_undo(undone_row.id, user_id=str(amy.id))
    expired = await undo_store.record_undo(
        user_id=str(amy.id), session_id='s1', target_kind='theme',
        label='Expired', before={'mode': ''}, after={'mode': 'dark'},
        now=time.time() - 4000, ttl_seconds=60,
    )
    bobs = await undo_store.record_undo(
        user_id=str(bob.id), session_id='s1', target_kind='theme',
        label='Bobs', before={'mode': ''}, after={'mode': 'dark'},
    )

    with _auth_override(amy) as app:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            st = await client.post('/api/v1/app-control/undo/status', json={
                'undo_ids': [applied.id, undone_row.id, expired.id, bobs.id, 'und_missing'],
            })
            assert st.status_code == 200, st.text
            assert st.json() == {
                'states': {
                    applied.id: 'applied',
                    undone_row.id: 'undone',
                    expired.id: 'expired',
                }
            }

            # Max 100 validation
            too_many = await client.post('/api/v1/app-control/undo/status', json={
                'undo_ids': [f'und_{i:016x}' for i in range(101)],
            })
            assert too_many.status_code == 422

            # GET /undo returns unexpired pending for caller only
            all_pending = await client.get('/api/v1/app-control/undo')
            assert all_pending.status_code == 200
            ids = [item['undo_id'] for item in all_pending.json()['items']]
            assert set(ids) == {applied.id, applied_s2.id}

            # Optional ?session_id= filter
            s1_only = await client.get('/api/v1/app-control/undo', params={'session_id': 's1'})
            assert s1_only.status_code == 200
            assert [item['undo_id'] for item in s1_only.json()['items']] == [applied.id]


async def test_prune_oldest_pending_over_limit_and_list_cap_20(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    base = time.time()
    created_ids = []
    for i in range(55):
        row = await undo_store.record_undo(
            user_id=str(amy.id),
            target_kind='theme',
            label=f'Change {i}',
            before={'i': i},
            after={'i': i + 1},
            now=base + i * 0.01,
        )
        created_ids.append(row.id)

    remaining = await undo_store.AppControlUndo.find({'user_id': str(amy.id), 'status': 'pending'})
    assert len(remaining) == undo_store.MAX_PENDING_PER_USER
    remaining_ids = {r.id for r in remaining}
    # Oldest 5 were pruned, newest 50 remain
    for old_id in created_ids[:5]:
        assert old_id not in remaining_ids
    for kept_id in created_ids[5:]:
        assert kept_id in remaining_ids

    # GET /undo caps at 20 newest
    listed = await undo_store.list_pending(str(amy.id))
    assert len(listed) == 20
    assert listed[0]['undo_id'] == created_ids[-1]


async def test_secret_redaction_before_persistence(db):
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    raw_openai = 'sk-proj-abcdefghijklmnopqrstuvwxyz123456'
    raw_gh = 'ghp_1234567890abcdefghijklmnopqrstuvwx'
    raw_pem = '-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----'

    row = await undo_store.record_undo(
        user_id=str(amy.id),
        target_kind='setting',
        label='Redaction test',
        before={
            'api_key': 'super-secret-value',
            'nested': {'Authorization': 'Bearer topsecret', 'note': f'key={raw_openai}'},
            'client_secret': 'shhh',
            'service_account': {'client_email': 'bot@example.iam'},
            'credential': 'cred-value',
        },
        after={
            'password': 'my-password',
            'items': [f'token {raw_gh}', raw_pem, 'short sk-test123'],
            'safe': 'Nord',
        },
    )
    stored = await undo_store.AppControlUndo.get(row.id)
    assert stored is not None
    blob = stored.before_json + stored.after_json
    for leak in (
        'super-secret-value', 'Bearer topsecret', raw_openai, 'shhh',
        'bot@example.iam', 'cred-value', 'my-password', raw_gh, 'MIIEpAIBAAKCAQEA', 'sk-test123',
    ):
        assert leak not in blob
    assert stored.before_data()['api_key'] == '***'
    assert stored.before_data()['nested']['Authorization'] == '***'
    assert stored.before_data()['service_account'] == '***'
    assert stored.before_data()['credential'] == '***'
    assert '[REDACTED]' in stored.before_data()['nested']['note']
    assert stored.after_data()['safe'] == 'Nord'


def test_people_removal_includes_app_control_undo():
    from cognitrix import people_removal

    assert ('cognitrix.app_control.undo', 'AppControlUndo', 'user_id') in people_removal.PRIVATE


async def test_undo_endpoints_reject_api_keys_via_jwt_only(db):
    from types import SimpleNamespace

    from cognitrix.api.main import app
    from cognitrix.common.security import AuthContext, get_auth_context

    amy = await _user('Amy', 'amy@example.com')
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(
        user=amy, api_key=SimpleNamespace(id='key-1')
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            r_get = await client.get('/api/v1/app-control/undo')
            r_status = await client.post('/api/v1/app-control/undo/status', json={'undo_ids': []})
            r_exec = await client.post('/api/v1/app-control/undo/und_0000000000000000')
            assert r_get.status_code == 403
            assert r_status.status_code == 403
            assert r_exec.status_code == 403
    finally:
        app.dependency_overrides.pop(get_auth_context, None)


# --- ui_action bus -----------------------------------------------------------


async def test_emit_ui_action_scoping_monotonic_seq_and_suppression():
    from cognitrix.app_control.bus import emit_ui_action
    from cognitrix.safety import permissions
    from cognitrix.safety.approval_gate import web_turn_ctx
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    emitted: list[dict] = []

    async def capture(ev: dict):
        emitted.append(ev)

    # Normal web turn: monotonic seq and session match
    wt = web_turn_ctx.set({'emit': capture, 'session_id': 'sess-a', 'origin': 'web'})
    try:
        ev1 = await emit_ui_action('open_stage', {'target': {'kind': 'settings', 'section': 'appearance'}}, session_id='sess-a')
        ev2 = await emit_ui_action('refresh_store', {'stores': ['theme']}, session_id='sess-a')
        assert ev1 is not None and ev1['seq'] == 1 and ev1['ephemeral'] is True
        assert ev2 is not None and ev2['seq'] == 2 and ev2['ephemeral'] is False

        # Child session mismatch is suppressed
        assert await emit_ui_action('open_stage', {'target': {'kind': 'inbox'}}, session_id='sess-child') is None

        # Unsafe navigate URL is suppressed (absolute, protocol-relative, traversal)
        assert await emit_ui_action('navigate', {'path': 'https://evil.example/x'}, session_id='sess-a') is None
        assert await emit_ui_action('navigate', {'path': '//evil.example/x'}, session_id='sess-a') is None
        assert await emit_ui_action('navigate', {'path': '/settings/../admin'}, session_id='sess-a') is None
        assert await emit_ui_action('navigate', {'path': '/settings/appearance'}, session_id='sess-a') is not None

        # Unattended turn suppresses hijack-sensitive actions
        u_tok = permissions.unattended_turn.set(True)
        try:
            assert await emit_ui_action('open_stage', {'target': {'kind': 'inbox'}}, session_id='sess-a') is None
        finally:
            permissions.unattended_turn.reset(u_tok)

        # Guest run suppresses hijack-sensitive actions
        g_tok = permissions.guest_run.set(True)
        try:
            assert await emit_ui_action('set_ui', {'key': 'language', 'value': 'fr'}, session_id='sess-a') is None
        finally:
            permissions.guest_run.reset(g_tok)

        # Public link suppresses hijack-sensitive actions
        p_tok = permissions.public_tools.set(frozenset({'search_knowledge'}))
        try:
            assert await emit_ui_action('open_stage', {'target': {'kind': 'inbox'}}, session_id='sess-a') is None
        finally:
            permissions.public_tools.reset(p_tok)

        # API key restricted context suppresses hijack-sensitive actions
        ec_tok = set_execution_context(ToolExecutionContext(user_id='u1', api_key_id='key-1'))
        try:
            assert await emit_ui_action('manage_thread', {'op': 'pin'}, session_id='sess-a') is None
        finally:
            reset_execution_context(ec_tok)
    finally:
        web_turn_ctx.reset(wt)

    # Channel origin (caller_limits.of_turn()) suppresses hijack-sensitive actions
    wt_chan = web_turn_ctx.set({'emit': capture, 'session_id': 'sess-a', 'origin': 'channel:slack'})
    try:
        assert await emit_ui_action('open_stage', {'target': {'kind': 'inbox'}}, session_id='sess-a') is None
    finally:
        web_turn_ctx.reset(wt_chan)

    # Parity with guard.require_own_turn: worker_scope and web_turn_ctx flags suppress hijack-sensitive actions
    from cognitrix.swarms.tool_sets import Scope, worker_scope

    wt_norm = web_turn_ctx.set({'emit': capture, 'session_id': 'sess-a', 'origin': 'web'})
    try:
        w_tok = worker_scope.set(Scope(frozenset({'read'}), ()))
        try:
            assert await emit_ui_action('open_stage', {'target': {'kind': 'inbox'}}, session_id='sess-a') is None
        finally:
            worker_scope.reset(w_tok)
    finally:
        web_turn_ctx.reset(wt_norm)

    for ctx_flag in (
        {'unattended_turn': True},
        {'parent_session_id': 'parent-sess-1'},
        {'guest': True},
        {'public': True},
    ):
        wt_flag = web_turn_ctx.set({'emit': capture, 'session_id': 'sess-a', 'origin': 'web', **ctx_flag})
        try:
            assert await emit_ui_action('open_stage', {'target': {'kind': 'inbox'}}, session_id='sess-a') is None
        finally:
            web_turn_ctx.reset(wt_flag)

    # Failing emit callback never raises
    async def broken_emit(_ev):
        raise RuntimeError('socket closed')

    wt_bad = web_turn_ctx.set({'emit': broken_emit, 'session_id': 'sess-a', 'origin': 'web'})
    try:
        assert await emit_ui_action('refresh_store', {'stores': ['theme']}, session_id='sess-a') is None
    finally:
        web_turn_ctx.reset(wt_bad)

    assert [e['seq'] for e in emitted] == [1, 2, 3]


@pytest.mark.parametrize('bad_route', [
    'https://evil.com',
    'http://evil.com/settings',
    'javascript:alert(1)',
    '//evil.com',
    '//evil.com/path',
    '/a/../b',
    '/a/%2e%2e/b',
    '/settings\r\nX-Injected: 1',
    '/settings\x00',
    'settings/appearance',
    '',
])
def test_stage_link_rejects_unsafe_routes(bad_route):
    from pydantic import ValidationError

    from cognitrix.app_control.models import StageLink

    with pytest.raises(ValidationError):
        StageLink(label='Bad', route=bad_route)


@pytest.mark.parametrize('good_route', [
    '/',
    '/settings/appearance',
    '/home?chat=sess_123&tab=1',
    '/inbox',
])
def test_stage_link_accepts_safe_internal_routes(good_route):
    from cognitrix.app_control.models import StageLink

    link = StageLink(label='Ok', route=good_route)
    assert link.route == good_route


# --- ToolOutcome serialization & code_mode aggregation -----------------------


def test_tool_outcome_serialization_strips_empty_app_control_fields():
    from cognitrix.app_control.models import ChangeNoticePayload
    from cognitrix.tools.utils import ToolOutcome

    plain = ToolOutcome.success('hello').model_dump()
    for omitted in ('card', 'files', 'page', 'undo', 'notices', 'widget', 'widgets', 'ui_action'):
        assert omitted not in plain

    notice = ChangeNoticePayload(
        undo_id='und_1234567890abcdef',
        category='theme',
        label='Theme: Nord',
        detail='dark',
        expires_at='2026-12-25T17:15:00Z',
        state='applied',
        stage_link=None,
    )
    rich = ToolOutcome.success(
        'changed',
        undo=notice,
        notices=[notice],
        widget={'widget_id': 'w1', 'kind': 'settings_card'},
        widgets=[{'widget_id': 'w1', 'kind': 'settings_card'}],
        ui_action={'action': 'refresh_store', 'stores': ['theme']},
    )
    dumped = rich.model_dump()
    assert dumped['undo']['undo_id'] == 'und_1234567890abcdef'
    assert len(dumped['notices']) == 1
    assert dumped['widget']['widget_id'] == 'w1'
    assert len(dumped['widgets']) == 1
    assert dumped['ui_action']['action'] == 'refresh_store'

    # Round-trips cleanly via model_validate
    restored = ToolOutcome.model_validate(dumped)
    assert restored.undo == dumped['undo']
    assert restored.notices == dumped['notices']
    assert restored.widgets == dumped['widgets']


async def test_code_mode_aggregates_notices_and_widgets_on_success_and_error():
    pytest.importorskip('py_mini_racer')

    import cognitrix.agents  # noqa: F401
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.tool import tool
    from cognitrix.tools.utils import ToolOutcome

    @tool(category='test')
    async def emit_change(idx: int) -> ToolOutcome:
        """Emit a ChangeNotice and InlineWidget."""
        uid = f'und_{idx:016x}'
        notice = {
            'undo_id': uid,
            'category': 'setting',
            'label': f'Change {idx}',
            'detail': None,
            'expires_at': '2026-12-25T18:00:00Z',
            'state': 'applied',
            'stage_link': None,
        }
        widget = {'widget_id': f'w_{idx}', 'kind': 'settings_card', 'title': f'Card {idx}'}
        # Return both undo + notices (same undo_id) and widget + widgets to test dedup
        return ToolOutcome.success(
            f'ok {idx}',
            undo=notice,
            notices=[notice],
            widget=widget,
            widgets=[widget],
        )

    run_code = ToolManager.get_by_name('run_code')
    assert run_code is not None
    agent = Agent(
        name='Tester',
        llm=LLM(provider='openai', base_url='http://example.invalid', api_key='test', model='test'),
        system_prompt='Test',
        tools=[emit_change, run_code],
    )

    # 1. Success with deduplication and caps (25 calls -> 20 notices, 8 widgets)
    res_ok = await run_code.run(
        code="""
            for (let i = 0; i < 25; i++) {
                await tools.emit_change({idx: i});
            }
            // Repeat idx 0 to verify undo_id/widget_id deduplication
            await tools.emit_change({idx: 0});
            return "done";
        """,
        parent=agent,
        interface='cli',
    )
    assert res_ok.outcome.status == 'success', res_ok.outcome.text
    assert len(res_ok.outcome.notices) == 20
    assert len({n['undo_id'] for n in res_ok.outcome.notices}) == 20
    assert len(res_ok.outcome.widgets) == 8
    assert len({w['widget_id'] for w in res_ok.outcome.widgets}) == 8

    # 2. Failure after earlier mutations still preserves aggregated notices & widgets
    res_err = await run_code.run(
        code="""
            await tools.emit_change({idx: 1});
            await tools.emit_change({idx: 2});
            throw new Error("boom after changes");
        """,
        parent=agent,
        interface='cli',
    )
    assert res_err.outcome.status == 'error'
    assert [n['undo_id'] for n in res_err.outcome.notices] == [f'und_{1:016x}', f'und_{2:016x}']
    assert [w['widget_id'] for w in res_err.outcome.widgets] == ['w_1', 'w_2']


async def test_theme_create_undo_cancelled_after_commit_finalizes_claim(db, monkeypatch):
    from cognitrix import themes
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    with _as(amy, session_id='sess-theme-cancel'):
        outcome = (await _set_theme(
            action='create',
            name='Solstice',
            light_background='#ffffff',
            light_text='#111111',
            light_accent='#0f766e',
            dark_background='#0b1020',
            dark_text='#f8fafc',
            dark_accent='#2dd4bf',
        )).outcome
    assert outcome is not None and outcome.status == 'success', outcome.text if outcome else ''
    undo_id = outcome.undo['undo_id']
    rec = await undo_store.AppControlUndo.get(undo_id)
    assert rec is not None and 'created' in rec.before_data()

    committed = asyncio.Event()
    gate = asyncio.Event()
    orig_restore = themes.restore_snapshot

    async def restore_then_hang(*args, **kwargs):
        res = await orig_restore(*args, **kwargs)
        committed.set()
        await gate.wait()
        return res

    monkeypatch.setattr(themes, 'restore_snapshot', restore_then_hang)

    task = asyncio.create_task(undo_store.execute_undo(undo_id, user_id=str(amy.id)))
    await committed.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Live state now has theme=None while before_data held created=<id>; recovery must finalize.
    reloaded = await undo_store.AppControlUndo.get(undo_id)
    assert reloaded is not None and reloaded.status == 'undone'

    retry = await undo_store.execute_undo(undo_id, user_id=str(amy.id))
    assert retry['status'] == 'already_undone'
    assert retry['refresh_stores'] == ['theme']


async def test_theme_create_stale_undoing_lease_recovers_committed_restore(db):
    from cognitrix import themes
    from cognitrix.app_control import undo as undo_store

    amy = await _user('Amy', 'amy@example.com')
    with _as(amy, session_id='sess-theme-lease'):
        outcome = (await _set_theme(
            action='create',
            name='Equinox',
            light_background='#fafafa',
            light_text='#18181b',
            light_accent='#2563eb',
            dark_background='#09090b',
            dark_text='#fafafa',
            dark_accent='#60a5fa',
        )).outcome
    assert outcome is not None and outcome.status == 'success', outcome.text if outcome else ''
    undo_id = outcome.undo['undo_id']
    rec = await undo_store.AppControlUndo.get(undo_id)
    assert rec is not None

    # Simulate commit succeeding, then hard process crash leaving row in 'undoing'.
    await themes.restore_snapshot(str(amy.id), rec.before_data())
    base_ts = float(rec.created_at_ts)
    await undo_store.AppControlUndo.update_one(
        {'id': rec.id, 'user_id': str(amy.id)},
        {'status': 'undoing', 'claimed_at_ts': base_ts + 5.0},
    )

    # Past the 30s claim lease -> recovers committed theme creation deletion cleanly.
    res = await undo_store.execute_undo(
        undo_id,
        user_id=str(amy.id),
        now=base_ts + 5.0 + undo_store.UNDO_CLAIM_LEASE_SECONDS + 1.0,
    )
    assert res['status'] == 'already_undone'
    assert res['refresh_stores'] == ['theme']
    reloaded = await undo_store.AppControlUndo.get(undo_id)
    assert reloaded is not None and reloaded.status == 'undone'
