# ruff: noqa: F811  (pytest fixtures imported from test_swarms)
"""Workers always hand back a result.

A coding agent CLI past its token cap is not stopped after its answer is
written; a worker cut off by its time limit or token cap gets its result
written up from its work; one stopped by the lead keeps what it wrote; a
result is saved before its copy is committed, and a stop that lands then
does not wipe it.
"""
import asyncio
from types import SimpleNamespace

from tests.test_swarms import _call, _lead, _settle, _swarm_id, db, world  # noqa: F401


async def _wait_for(sid, status, tries=100):
    from cognitrix.swarms import service

    for _ in range(tries):
        worker = (await service.workers_of(sid))[0]
        if worker.status == status:
            return worker
        await asyncio.sleep(0.05)
    return worker


async def _wait_for_name(sid, name, status, tries=100):
    from cognitrix.swarms import service

    for _ in range(tries):
        worker = next(w for w in await service.workers_of(sid) if w.name == name)
        if worker.status == status:
            return worker
        await asyncio.sleep(0.05)
    return worker


async def test_a_cli_worker_past_its_cap_is_told_to_finish_not_stopped(monkeypatch):
    from cognitrix import usage
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmWorker

    told, stopped = [], []
    monkeypatch.setattr(service, '_tell_worker', lambda sid, name, text: told.append(text) or True)
    run = SimpleNamespace(running=True)
    run.stop = lambda: stopped.append(True)
    live = service._Live(swarm_id='s1', user_key='u1')
    live.runs['w'] = run
    worker = SwarmWorker(swarm_id='s1', user_id='u1', name='w', max_tokens=1_000)
    count = service._counter(live, SimpleNamespace(id='s1'), worker)
    # The CLI tells its whole turn's usage at once, after its answer.
    token = usage._model.set(('claude-code', 'claude-opus-5-5'))
    try:
        count({'prompt_tokens': 5_000, 'completion_tokens': 0})
    finally:
        usage._model.reset(token)  # the event loop's context is shared with later tests
    await asyncio.sleep(0)
    assert stopped == [] and live.capped['w'] == 2
    assert len(told) == 1 and 'reply now with your complete result' in told[0]
    # No more turns for it.
    assert service.out_of_tokens(live, worker)


async def test_a_timed_out_worker_hands_back_a_written_up_result(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__

    async def slow(self, text, agent, *args, **kwargs):
        if '## Your job' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': 'Running the tests now.',
                      'tool_calls': [{'function': {'name': 'Bash'}}]},
                     {'role': 'tool', 'content': '41 passed, 1 failed: test_expiry'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        await asyncio.sleep(30)

    asked = []

    async def ask(llm, system, prompt, failed=None):
        asked.append(prompt)
        return 'Summary: 41 tests pass, test_expiry fails.\nNot done: the fix.'

    async def judge(swarm, why=None):
        return object()

    monkeypatch.setattr(Session, '__call__', slow)
    monkeypatch.setattr(service, 'worker_timeout', lambda: 0.3)
    monkeypatch.setattr(service, '_ask', ask)
    monkeypatch.setattr(service, '_judge_llm', judge)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'name': 'w', 'brief': 'run the tests'}]))
    await _settle()
    worker = await _wait_for(sid, 'done')
    assert worker.status == 'done', worker.error
    text = open(worker.result_path, encoding='utf-8').read()
    assert text.startswith('Summary: 41 tests pass') and 'Cut short at its time limit' in text
    assert '41 passed, 1 failed' in asked[0] and 'Called: Bash' in asked[0] and 'run the tests' in asked[0]


async def test_a_capped_worker_with_only_a_half_line_gets_it_written_up(db, world, monkeypatch):
    from cognitrix import usage
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__

    async def long_turn(self, text, agent, *args, **kwargs):
        if '## Your job' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': 'Found three prices; checking the fourth.'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        usage.log({'prompt_tokens': 5_000, 'completion_tokens': 0})
        await asyncio.sleep(5)

    async def ask(llm, system, prompt, failed=None):
        return 'Summary: three prices found.\nNot done: the fourth.'

    async def judge(swarm, why=None):
        return object()

    monkeypatch.setattr(Session, '__call__', long_turn)
    monkeypatch.setattr(service, '_ask', ask)
    monkeypatch.setattr(service, '_judge_llm', judge)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'name': 'w', 'brief': 'look', 'max_tokens': 1_000}]))
    await _settle()
    worker = await _wait_for(sid, 'done')
    text = open(worker.result_path, encoding='utf-8').read()
    assert text.startswith('Summary: three prices found') and 'Cut short at its token cap' in text


async def test_a_worker_stopped_by_the_lead_keeps_what_it_wrote(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__
    started = asyncio.Event()

    async def long_turn(self, text, agent, *args, **kwargs):
        if '## Your job' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': 'Acme is $10 a seat.'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(Session, '__call__', long_turn)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'name': 'w', 'brief': 'look'}]))
    await asyncio.wait_for(started.wait(), 5)
    await service.stop_worker('u1', sid, 'w')
    worker = await _wait_for(sid, 'stopped')
    assert worker.status == 'stopped' and worker.summary == 'Acme is $10 a seat.'
    swarm = await service.get_swarm('u1', sid)
    report = service.report_text(swarm, [worker], [worker])
    assert 'What it had written when it stopped:\nAcme is $10 a seat.' in report


async def test_the_result_is_saved_before_its_copy_is_committed(db, world, monkeypatch):
    from cognitrix.swarms import service, worktrees
    from cognitrix.swarms.models import SwarmWorker
    from cognitrix.tools.swarm import spawn_workers

    gate = asyncio.Event()
    seen = {}

    def slow_commit(tree, message):
        seen['committing'] = True
        asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(5)
        return {**tree, 'changed': ['a.py']}

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(worktrees, 'commit', slow_commit)
    real_save = service._save_result

    def save(swarm, worker, reply):
        # Every worker gets a copy of its own here.
        worker.worktree = {'path': '/nowhere', 'branch': 'b'}
        return real_save(swarm, worker, reply)

    monkeypatch.setattr(service, '_save_result', save)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[
        {'name': 'w', 'brief': 'look'}, {'name': 'next', 'brief': 'build on it', 'depends_on': ['w']}]))
    worker = await _wait_for(sid, 'done')
    assert worker.status == 'done' and seen.get('committing')
    # A worker waiting for its branch does not start before the commit (another
    # worker ending meanwhile advances the swarm), nor does the swarm end.
    await service._advance(sid)
    await asyncio.sleep(0.2)
    after = (await service.workers_of(sid))[1]
    assert after.status == 'queued'
    assert (await service.get_swarm('u1', sid)).status == 'running'
    # A stop now finds nothing to stop and leaves the result alone.
    await service.stop_worker('u1', sid, 'w')
    assert (await SwarmWorker.get(str(worker.id))).status == 'done'
    gate.set()
    await _settle()
    assert (await SwarmWorker.get(str(worker.id))).worktree['changed'] == ['a.py']
    assert (await _wait_for_name(sid, 'next', 'done')).status == 'done'


async def test_a_worker_stopped_after_its_answer_counts_as_done(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__
    started = asyncio.Event()

    async def waits_on_a_background_command(self, text, agent, *args, **kwargs):
        if '## Your job' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': 'Summary: all suites pass.'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(Session, '__call__', waits_on_a_background_command)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'name': 'w', 'brief': 'test it'}]))
    await asyncio.wait_for(started.wait(), 5)
    await service.stop_worker('u1', sid, 'w')
    worker = await _wait_for(sid, 'done')
    assert worker.status == 'done' and 'all suites pass' in open(worker.result_path, encoding='utf-8').read()
