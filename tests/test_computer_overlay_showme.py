"""Tests for Overlay "Show Me" mode, countdown/cancel API, and Tauri overlay contracts
(cognitrix/computer/overlay.py, routes/computer_overlay.py, tools/overlay.py,
desktop/src-tauri/src/overlay.rs, lib.rs, overlay.html, stop.html)."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import cognitrix.computer as computer
from cognitrix.api.routes.computer_overlay import overlay_api
from cognitrix.computer import ActionEvent, Actor, Snapshot, current_actor, overlay
from cognitrix.tools import misc
from cognitrix.tools.overlay import show_on_screen


async def test_existing_cursor_action_event_streaming_backward_compatible():
    queue = overlay.hub.subscribe()
    try:
        ev = ActionEvent(
            window_id=12,
            action='click',
            x=240,
            y=380,
            label='Clicking Save in Notes',
            agent='Coder',
            agent_id='agent-1',
            session_id='sess-1',
            user_id='user-1',
        )
        overlay.hub._on_event(ev)
        item = await asyncio.wait_for(queue.get(), timeout=1.0)
    finally:
        overlay.hub.unsubscribe(queue)

    assert item == {
        'window_id': 12,
        'action': 'click',
        'x': 240,
        'y': 380,
        'label': 'Clicking Save in Notes',
        'agent': 'Coder',
        'agent_id': 'agent-1',
    }
    assert overlay.hub.last_seen['agent-1'] == ('user-1', 'sess-1')


async def test_hub_emit_overlay_and_showme_helpers():
    queue = overlay.hub.subscribe()
    token = current_actor.set(Actor(agent_id='guide-1', agent='Guide'))
    try:
        overlay.show_highlight(100, 200, 150, 50, label='Click Save', duration_ms=4000, window_id=7)
        h = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert h['kind'] == 'highlight'
        assert (h['x'], h['y'], h['width'], h['height']) == (100, 200, 150, 50)
        assert h['label'] == 'Click Save' and h['duration_ms'] == 4000
        assert h['window_id'] == 7 and h['agent'] == 'Guide' and h['agent_id'] == 'guide-1'

        overlay.show_circle(320, 180, radius=42, label='Menu')
        c = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert c['kind'] == 'circle'
        assert (c['x'], c['y'], c['radius']) == (320, 180, 42)
        assert c['label'] == 'Menu' and c['duration_ms'] == 5000

        overlay.show_note(500, 300, 'Enter the invoice number here', duration_ms=100)
        n = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert n['kind'] == 'note'
        assert (n['x'], n['y']) == (500, 300)
        assert n['label'] == 'Enter the invoice number here'
        assert n['duration_ms'] == overlay.MIN_DURATION_MS  # clamped safely

        overlay.clear_annotations('guide-1')
        clr = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert clr['kind'] == 'clear' and clr['agent_id'] == 'guide-1'

        custom = overlay.hub.emit_overlay({'kind': 'custom', 'action': 'overlay:custom', 'label': 'hi'})
        got = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert got == custom and got['kind'] == 'custom'
    finally:
        current_actor.reset(token)
        overlay.hub.unsubscribe(queue)


async def test_show_on_screen_tool_all_kinds_and_validation():
    queue = overlay.hub.subscribe()
    parent = SimpleNamespace(id='agent-showme', name='Helper')
    try:
        r1 = await show_on_screen.run(
            kind='highlight', x=50, y=60, label='Start here', width=140, height=48, duration_ms=3500, parent=parent
        )
        assert 'Showing highlight at (50, 60)' in r1.content
        ev1 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev1['kind'] == 'highlight' and (ev1['x'], ev1['y'], ev1['width'], ev1['height']) == (50, 60, 140, 48)
        assert ev1['agent'] == 'Helper' and ev1['agent_id'] == 'agent-showme'

        r2 = await show_on_screen.run(kind='circle', x=200, y=220, radius=40, label='Icon', parent=parent)
        assert 'Showing circle at (200, 220)' in r2.content
        ev2 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev2['kind'] == 'circle' and ev2['radius'] == 40

        r3 = await show_on_screen.run(kind='note', x=400, y=100, label='Pick Q4', parent=parent)
        assert 'Showing note at (400, 100)' in r3.content
        ev3 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev3['kind'] == 'note' and ev3['label'] == 'Pick Q4'

        r4 = await show_on_screen.run(kind='clear', parent=parent)
        assert 'Cleared' in r4.content
        ev4 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert ev4['kind'] == 'clear' and ev4['agent_id'] == 'agent-showme'

        # Validation failures do not emit bogus events.
        bad_kind = await show_on_screen.run(kind='laser', x=10, y=10)
        assert 'Unsupported overlay kind' in bad_kind.content
        missing_xy = await show_on_screen.run(kind='highlight')
        assert 'x and y' in missing_xy.content
        missing_note_label = await show_on_screen.run(kind='note', x=10, y=10, label='   ')
        assert 'label is required' in missing_note_label.content
        assert queue.empty()
    finally:
        overlay.hub.unsubscribe(queue)


async def test_show_on_screen_maps_window_snapshot_coordinates(monkeypatch):
    fake_driver = SimpleNamespace(
        _snapshots={1: Snapshot('s1', 1, [], origin=(100, 50), size=(1600, 1000), scale=2.0)}
    )
    monkeypatch.setattr(computer, '_driver', fake_driver)

    queue = overlay.hub.subscribe()
    try:
        # Image pixels (200, 100) with scale=2 and origin=(100, 50) -> screen (500, 250).
        await show_on_screen.run(kind='highlight', x=200, y=100, width=100, height=40, window_id=1)
        ev = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert (ev['x'], ev['y'], ev['width'], ev['height']) == (500, 250, 200, 80)

        # Normalized 0-1000 grid coordinates: (500, 500) on 800x500 image -> (400, 250) -> screen (900, 550).
        tok = misc.coords_normalized.set(True)
        try:
            await show_on_screen.run(kind='circle', x=500, y=500, radius=100, window_id=1)
        finally:
            misc.coords_normalized.reset(tok)
        ev2 = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert (ev2['x'], ev2['y'], ev2['radius']) == (900, 550, 100)
    finally:
        overlay.hub.unsubscribe(queue)


async def test_wait_countdown_completes_and_emits_lifecycle_events():
    queue = overlay.hub.subscribe()
    try:
        res = await overlay.wait_countdown(0.05, 'Sending email', countdown_id='cd-complete', agent='Mailer', agent_id='a1')
        start_ev = await asyncio.wait_for(queue.get(), timeout=1.0)
        end_ev = await asyncio.wait_for(queue.get(), timeout=1.0)
    finally:
        overlay.hub.unsubscribe(queue)

    assert res.completed is True and res.cancelled is False and bool(res) is True
    assert res.countdown_id == 'cd-complete'
    assert start_ev['kind'] == 'countdown' and start_ev['countdown_id'] == 'cd-complete'
    assert start_ev['seconds'] == pytest.approx(0.05, abs=0.01)
    assert end_ev['kind'] == 'countdown_end' and end_ev['action'] == 'overlay:countdown_done'
    assert end_ev['countdown_id'] == 'cd-complete'


async def test_cancel_countdown_wakes_wait_countdown_immediately():
    queue = overlay.hub.subscribe()
    try:
        t0 = time.monotonic()
        wait_task = asyncio.create_task(
            overlay.wait_countdown(5.0, 'Deleting item', countdown_id='cd-abort', agent_id='a2')
        )
        start_ev = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert start_ev['kind'] == 'countdown' and start_ev['countdown_id'] == 'cd-abort'

        cancelled = overlay.cancel_countdown('cd-abort', reason='user_cancelled')
        assert cancelled == ['cd-abort']
        # Cancelling again is idempotent once unregistered.
        res = await asyncio.wait_for(wait_task, timeout=1.0)
        elapsed = time.monotonic() - t0
        end_ev = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert queue.empty()  # single countdown_end, no duplicates
    finally:
        overlay.hub.unsubscribe(queue)

    assert elapsed < 1.0
    assert res.completed is False and res.cancelled is True and bool(res) is False
    assert res.reason == 'user_cancelled'
    assert end_ev['kind'] == 'countdown_end' and end_ev['action'] == 'overlay:countdown_cancel'


async def test_overlay_stop_cancels_matching_agent_countdown(monkeypatch):
    monkeypatch.setattr(computer, 'get_driver', lambda: SimpleNamespace(stop_agent=lambda aid: None))
    t1 = asyncio.create_task(overlay.wait_countdown(5.0, 'Send A', countdown_id='cd-a', agent_id='agent-a'))
    t2 = asyncio.create_task(overlay.wait_countdown(0.12, 'Send B', countdown_id='cd-b', agent_id='agent-b'))
    await asyncio.sleep(0.02)

    overlay.stop('agent-a')
    res_a = await asyncio.wait_for(t1, timeout=1.0)
    res_b = await asyncio.wait_for(t2, timeout=1.0)
    assert res_a.cancelled is True and res_a.reason == 'agent_stopped'
    assert res_b.completed is True


def test_countdown_cancel_endpoint_requires_desktop_token(monkeypatch):
    app = FastAPI()
    app.include_router(overlay_api)
    client = TestClient(app)

    monkeypatch.delenv('COGNITRIX_DESKTOP_TOKEN', raising=False)
    assert client.post('/computer/overlay/countdown/cancel', json={'countdown_id': 'x'}).status_code == 404

    monkeypatch.setenv('COGNITRIX_DESKTOP_TOKEN', 'desk-secret')
    assert client.post(
        '/computer/overlay/countdown/cancel',
        json={'countdown_id': 'x'},
        headers={'X-Cognitrix-Desktop-Token': 'wrong'},
    ).status_code == 404

    called = []
    monkeypatch.setattr('cognitrix.computer.overlay.cancel_countdown', lambda cid=None: called.append(cid) or ['cd-9'])
    resp = client.post(
        '/computer/overlay/countdown/cancel',
        json={'countdown_id': 'cd-9'},
        headers={'X-Cognitrix-Desktop-Token': 'desk-secret'},
    )
    assert resp.status_code == 200
    assert resp.json() == {'cancelled': ['cd-9']}
    assert called == ['cd-9']

    # Empty body cancels all active countdowns.
    resp_all = client.post(
        '/computer/overlay/countdown/cancel',
        json={},
        headers={'X-Cognitrix-Desktop-Token': 'desk-secret'},
    )
    assert resp_all.status_code == 200
    assert called == ['cd-9', None]


def test_desktop_rust_and_html_overlay_contracts():
    overlay_rs = Path('desktop/src-tauri/src/overlay.rs').read_text(encoding='utf-8')
    lib_rs = Path('desktop/src-tauri/src/lib.rs').read_text(encoding='utf-8')
    overlay_html = Path('desktop/splash/overlay.html').read_text(encoding='utf-8')
    stop_html = Path('desktop/splash/stop.html').read_text(encoding='utf-8')

    # Rust Action deserialization & cancel endpoint.
    for field in ('kind:', 'width:', 'height:', 'radius:', 'duration_ms:', 'countdown_id:', 'seconds:'):
        assert field in overlay_rs
    assert '/api/v1/computer/overlay/countdown/cancel' in overlay_rs
    assert 'pub fn cancel_countdown' in overlay_rs
    assert 'fn overlay_cancel_countdown' in lib_rs
    assert 'overlay_cancel_countdown,' in lib_rs

    # overlay.html annotations + reduced motion + safe DOM text handling.
    for token in ('annotation-highlight', 'annotation-circle', 'annotation-note', 'prefers-reduced-motion', 'scheduleFade'):
        assert token in overlay_html
    assert 'innerHTML' not in overlay_html

    # stop.html countdown progress bar + Cancel button.
    for token in ('agentCountdown', 'overlay_cancel_countdown', 'progressBar', 'id="cancel"'):
        assert token in stop_html
    assert 'innerHTML' not in stop_html

    # H5: lazy WebView load readiness tracking + on_page_load flush for both windows.
    for token in (
        'PageLoadEvent::Finished',
        'on_page_load',
        'cursor_ready',
        'stop_ready',
        'pending_cursor_js',
        'pending_stop_js',
        'flush_cursor',
        'flush_stop',
    ):
        assert token in overlay_rs

    # M16: independent cursor/stop hide deadlines, immediate hide when !cursor_enabled,
    # and cancel_countdown emits countdown_end only AFTER post_engine succeeds.
    assert 'cursor_hide_after' in overlay_rs
    assert 'stop_hide_after' in overlay_rs
    assert 'hide_windows' in overlay_rs
    cancel_fn_start = overlay_rs.index('pub fn cancel_countdown')
    cancel_fn_body = overlay_rs[cancel_fn_start:overlay_rs.index('pub fn current_agent')]
    assert cancel_fn_body.index('post_engine(') < cancel_fn_body.index('countdown_end')
    assert 'cancelErrorUntil' in stop_html

    # L1: autogenerated Tauri permission file for overlay_cancel_countdown matches overlay_stop.toml format.
    perm_path = Path('desktop/src-tauri/permissions/autogenerated/overlay_cancel_countdown.toml')
    assert perm_path.exists()
    perm_text = perm_path.read_text(encoding='utf-8')
    assert 'identifier = "allow-overlay-cancel-countdown"' in perm_text
    assert 'commands.allow = ["overlay_cancel_countdown"]' in perm_text
    assert 'identifier = "deny-overlay-cancel-countdown"' in perm_text
    assert 'commands.deny = ["overlay_cancel_countdown"]' in perm_text
