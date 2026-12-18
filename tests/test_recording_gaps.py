"""Regression checks for the PR #351 recording gaps on the server side. Each
asserts the safe behaviour, so each fails until its gap is fixed."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from cognitrix import recordings
from cognitrix.computer import run_video
from tests.test_recordings import WEBM, _chat, db  # noqa: F401  (fixture)
from tests.test_run_video import FakeScreen, _in_run, _no_wait, server  # noqa: F401  (fixture)
from cognitrix.tools.utils import reset_execution_context


async def test_gap4_one_failed_upload_piece_does_not_lose_the_video(server, monkeypatch):  # noqa: F811
    """A transient error on one piece is retried, and the screen's file is not
    deleted while the upload is incomplete."""
    monkeypatch.setattr(run_video.asyncio, 'sleep', _no_wait(asyncio.sleep))
    screen = FakeScreen(b'0123456789')
    monkeypatch.setattr(run_video, '_screen_for', lambda *a: screen)
    real_append, failed = server.mod.append, []

    def flaky_append(rec, n, data):
        if n == 1 and not failed:
            failed.append(n)
            raise ConnectionError('server blip')
        return real_append(rec, n, data)
    server.mod.append = flaky_append

    token = _in_run('rg1')
    try:
        run_video.note_window_call('Click Element', {})
        await asyncio.sleep(0)
    finally:
        reset_execution_context(token)
    await asyncio.sleep(0)
    await run_video.end_run('rg1')

    finishes = [c for c in server if c[0] == 'finish']
    assert finishes == [('finish', 'rec1', 2.0, True)], f'saved incomplete after one blip: {finishes}'
    assert [c[2] for c in server if c[0] == 'append'] == [0, 1, 2]


async def test_gap5_a_task_can_turn_off_recording_of_its_runs(db, monkeypatch):  # noqa: F811
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.run import TaskRun

    run = SimpleNamespace(task_id='t1', requested_by='u1', status='running')
    task = SimpleNamespace(owner_id='u1', deleted_at=None, record=False)

    async def get_run(run_id):
        return run

    async def get_task(task_id):
        return task
    monkeypatch.setattr(TaskRun, 'get', get_run)
    monkeypatch.setattr(Task, 'get', get_task)
    assert not await recordings.should_record('u1', run_id='r1'), 'a task with recording off still records'


async def test_gap6_one_person_cannot_store_unlimited_recordings(db):  # noqa: F811
    cap = getattr(recordings, 'MAX_BYTES_PER_PERSON', None)
    assert cap is not None, 'no per-person storage cap exists'
    recordings.MAX_BYTES_PER_PERSON = len(WEBM) * 2
    try:
        for _ in range(2):
            chat = await _chat()
            rec = await recordings.start('u1', source='browser', chat_id=chat.id)
            await recordings.append(rec, 0, WEBM)
        chat = await _chat()
        rec = await recordings.start('u1', source='browser', chat_id=chat.id)
        with pytest.raises(recordings.Refused) as full:
            await recordings.append(rec, 0, WEBM)
        assert full.value.status == 413
    finally:
        recordings.MAX_BYTES_PER_PERSON = cap
