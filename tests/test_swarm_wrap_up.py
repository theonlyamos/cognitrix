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

import pytest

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
    # Neither stopped (its answer is written) nor told anything (that would ask for another answer).
    assert stopped == [] and told == [] and live.capped['w'] == 2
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
    assert worker.status == 'stopped' and worker.stopped_partial == 'Acme is $10 a seat.' and not worker.summary
    assert open(worker.result_path, encoding='utf-8').read() == 'Acme is $10 a seat.'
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
    await _lead()
    world.gate = asyncio.Event()
    sid = _swarm_id(await _call(spawn_workers, workers=[
        {'name': 'w', 'brief': 'look'}, {'name': 'next', 'brief': 'build on it', 'depends_on': ['w']}]))
    first = next(w for w in await service.workers_of(sid) if w.name == 'w')
    # It works in a copy of its own.
    await SwarmWorker.update_one({'id': first.id}, {'worktree': {'path': '/nowhere', 'branch': 'b'}})
    world.gate.set()
    worker = await _wait_for(sid, 'done')
    assert worker.status == 'done' and seen.get('committing')
    # A worker waiting for its branch does not start before the commit (another
    # worker ending meanwhile advances the swarm), nor does the swarm end.
    await service._advance(sid)
    await asyncio.sleep(0.2)
    after = (await service.workers_of(sid))[1]
    assert after.status == 'queued' and worker.branch_state == 'pending'
    assert (await service.get_swarm('u1', sid)).status == 'running'
    # The lead does not hear it ended yet, and it takes no new message meanwhile.
    assert await service.wait_for_report('u1', sid, 0.0) is None
    with pytest.raises(service.SwarmError):
        await service.send_message('u1', sid, 'w', 'one more thing')
    # A stop now finds nothing to stop and leaves the result alone.
    await service.stop_worker('u1', sid, 'w')
    assert (await SwarmWorker.get(str(worker.id))).status == 'done'
    gate.set()
    await _settle()
    saved = await SwarmWorker.get(str(worker.id))
    assert saved.worktree['changed'] == ['a.py'] and saved.branch_state == ''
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


# --- review round on PR 322 ---------------------------------------------------

async def test_a_note_that_lands_with_the_answer_asks_for_no_other_answer():
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session

    session = Session(agent_id='a', user_id='u1')
    run = chat_runs.ChatRun(user_key='u1', agent_id='a', session_id=str(session.id), steerable=True)
    token = chat_runs.current_run.set(run)
    try:
        async def output(*args, **kwargs):
            return None

        run.steer('Your time is nearly up.', source='file_turns')
        assert await session._take_steering('web', output, None, answered=True) is False
        assert run.inbox == [] and not any(m.get('type') == 'steer' for m in session.chat)
        # Between tool rounds the same note is read, and a person's message always is.
        run.steer('Your time is nearly up.', source='file_turns')
        assert await session._take_steering('web', output, None) is True
        run.steer('Also check the docs.', source='web')
        assert await session._take_steering('web', output, None, answered=True) is True
    finally:
        chat_runs.current_run.reset(token)


async def test_a_timeout_with_only_the_brief_is_a_failure_and_holds_dependents(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__
    asked = []

    async def stalls(self, text, agent, *args, **kwargs):
        if '## Your job' not in text or 'build' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        await asyncio.sleep(30)

    async def ask(llm, system, prompt, failed=None):
        asked.append(prompt)
        return 'Summary: nothing.'

    async def judge(swarm, why=None):
        return object()

    monkeypatch.setattr(Session, '__call__', stalls)
    monkeypatch.setattr(service, 'worker_timeout', lambda: 0.3)
    monkeypatch.setattr(service, '_ask', ask)
    monkeypatch.setattr(service, '_judge_llm', judge)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[
        {'name': 'b', 'brief': 'build it'}, {'name': 't', 'brief': 'test it', 'depends_on': ['b']}]))
    await _settle()
    builder = await _wait_for_name(sid, 'b', 'failed')
    tester = await _wait_for_name(sid, 't', 'failed')
    assert builder.status == 'failed' and asked == []
    assert tester.status == 'failed' and not tester.chat_id


async def test_a_written_up_result_is_partial_and_its_dependents_do_not_start(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__

    async def half(self, text, agent, *args, **kwargs):
        if '## Your job' not in text or 'build' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': 'Building.', 'tool_calls': [{'function': {'name': 'Bash'}}]},
                     {'role': 'tool', 'content': 'compiled 3 of 5 modules'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        await asyncio.sleep(30)

    async def ask(llm, system, prompt, failed=None):
        return 'Summary: 3 of 5 modules compile.\nNot done: 2 modules.'

    async def judge(swarm, why=None):
        return object()

    monkeypatch.setattr(Session, '__call__', half)
    monkeypatch.setattr(service, 'worker_timeout', lambda: 0.3)
    monkeypatch.setattr(service, '_ask', ask)
    monkeypatch.setattr(service, '_judge_llm', judge)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[
        {'name': 'b', 'brief': 'build it'}, {'name': 't', 'brief': 'test it', 'depends_on': ['b']}]))
    await _settle()
    builder = await _wait_for_name(sid, 'b', 'done')
    tester = await _wait_for_name(sid, 't', 'failed')
    assert builder.cut_short.startswith('its time limit') and tester.status == 'failed'
    assert 'cut short' in tester.error and not tester.chat_id


async def test_a_write_up_saying_nothing_was_done_keeps_only_its_own_words_as_partial(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__

    async def barely(self, text, agent, *args, **kwargs):
        if '## Your job' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': 'Let me start by reading the code.'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        await asyncio.sleep(30)

    async def ask(llm, system, prompt, failed=None):
        return service.NOTHING_DONE

    async def judge(swarm, why=None):
        return object()

    monkeypatch.setattr(Session, '__call__', barely)
    monkeypatch.setattr(service, 'worker_timeout', lambda: 0.3)
    monkeypatch.setattr(service, '_ask', ask)
    monkeypatch.setattr(service, '_judge_llm', judge)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, workers=[{'name': 'w', 'brief': 'look'}]))
    await _settle()
    worker = await _wait_for(sid, 'done', tries=20)
    # Its own half line is all there is: kept as partial, never as a full result.
    assert worker.status == 'done' and worker.cut_short
    assert open(worker.result_path, encoding='utf-8').read().startswith('Let me start by reading the code.')


async def test_a_stop_while_its_result_is_written_up_starts_no_revision(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__
    gate, writing = asyncio.Event(), asyncio.Event()
    sent_back = []

    async def half(self, text, agent, *args, **kwargs):
        if '## Your job' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'tool', 'content': 'found two prices'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        await asyncio.sleep(30)

    async def ask(llm, system, prompt, failed=None):
        writing.set()
        await gate.wait()
        return 'Summary: two prices.'

    async def judge(swarm, why=None):
        return object()

    async def review(swarm, worker, reply):
        return 'revise', 'find the third price'

    async def send_back(live, swarm, worker, notes):
        sent_back.append(worker.name)
        return True

    monkeypatch.setattr(Session, '__call__', half)
    monkeypatch.setattr(service, 'worker_timeout', lambda: 0.3)
    monkeypatch.setattr(service, '_ask', ask)
    monkeypatch.setattr(service, '_judge_llm', judge)
    monkeypatch.setattr(service, '_review', review)
    monkeypatch.setattr(service, '_send_back', send_back)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, review=True, workers=[{'name': 'w', 'brief': 'prices'}]))
    await asyncio.wait_for(writing.wait(), 5)
    await service.stop_swarm('u1', sid)
    gate.set()
    await _settle()
    worker = await _wait_for(sid, 'done')
    assert sent_back == [] and worker.status == 'done' and 'two prices' in open(worker.result_path).read()


async def test_a_commit_that_takes_too_long_holds_dependents_off_the_old_code(db, world, monkeypatch):
    from cognitrix.swarms import service, worktrees
    from cognitrix.swarms.models import SwarmWorker
    from cognitrix.tools.swarm import spawn_workers

    gate = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_commit(tree, message):
        asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(5)
        return {**tree, 'changed': ['a.py']}

    monkeypatch.setattr(worktrees, 'commit', slow_commit)
    monkeypatch.setattr(service, 'COMMIT_WAIT_SECONDS', 0.2)
    await _lead()
    world.gate = asyncio.Event()
    sid = _swarm_id(await _call(spawn_workers, workers=[
        {'name': 'w', 'brief': 'look'}, {'name': 'next', 'brief': 'build on it', 'depends_on': ['w']}]))
    first = next(w for w in await service.workers_of(sid) if w.name == 'w')
    await SwarmWorker.update_one({'id': first.id}, {'worktree': {'path': '/nowhere', 'branch': 'b'}})
    world.gate.set()
    nxt = await _wait_for_name(sid, 'next', 'failed')
    assert nxt.status == 'failed' and 'could not be saved' in nxt.error and not nxt.chat_id
    # The copy stays its own until git is done: no merge meanwhile.
    with pytest.raises(service.SwarmError):
        await service.merge_worker('u1', sid, 'w')
    gate.set()
    await _settle()
    saved = await SwarmWorker.get(str(first.id))
    assert saved.worktree['changed'] == ['a.py'] and saved.branch_state == ''


async def test_a_restart_saves_the_branch_before_dependents_start(db, world, monkeypatch):
    from cognitrix.swarms import service, worktrees
    from cognitrix.swarms.models import SwarmRun, SwarmWorker
    from cognitrix.tools.swarm import spawn_workers

    commits = []

    def commit(tree, message):
        commits.append(tree['branch'])
        return {**tree, 'changed': ['a.py']}

    monkeypatch.setattr(worktrees, 'commit', commit)
    lead = await _lead()
    world.gate = asyncio.Event()
    sid = _swarm_id(await _call(spawn_workers, workers=[
        {'name': 'w', 'brief': 'look'}, {'name': 'next', 'brief': 'build on it', 'depends_on': ['w']}]))
    # The app stopped after w's result was saved and before its commit.
    for live in list(service._LIVE.values()):
        for task in list(live.tasks.values()):
            task.cancel()
        for run in list(live.runs.values()):
            if callable(getattr(run, 'stop', None)):
                run.stop()
    await _settle()
    service._LIVE.clear()
    world.gate.set()
    rows = {w.name: w for w in await service.workers_of(sid)}
    await SwarmWorker.update_one({'id': rows['w'].id}, {
        'status': 'done', 'summary': 'did it', 'branch_state': 'pending',
        'worktree': {'path': '/nowhere', 'branch': 'b'}})
    await SwarmWorker.update_one({'id': rows['next'].id}, {'status': 'queued', 'chat_id': ''})
    await SwarmRun.update_one({'id': sid}, {'status': 'running', 'session_id': str(lead.id)})
    assert await service.recover() == 1
    await _settle()
    nxt = await _wait_for_name(sid, 'next', 'done')
    saved = await SwarmWorker.get(str(rows['w'].id))
    assert commits == ['b'] and saved.branch_state == '' and nxt.status == 'done'


async def test_a_failing_reviewer_lookup_still_ends_the_worker(db, world, monkeypatch):
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    fake = Session.__call__

    async def stalls(self, text, agent, *args, **kwargs):
        if '## Your job' not in text:
            return await fake(self, text, agent, *args, **kwargs)
        self.chat = [*self.chat, {'role': 'user', 'content': text},
                     {'role': 'assistant', 'content': 'Half way: acme is $10.'}]
        await Session.update_one({'id': str(self.id)}, {'chat': self.chat})
        await asyncio.sleep(30)

    async def judge(swarm, why=None):
        raise TimeoutError('reviewer lookup timed out')

    monkeypatch.setattr(Session, '__call__', stalls)
    monkeypatch.setattr(service, 'worker_timeout', lambda: 0.3)
    monkeypatch.setattr(service, '_judge_llm', judge)
    await _lead()
    sid = _swarm_id(await _call(spawn_workers, review=True, workers=[{'name': 'w', 'brief': 'look'}]))
    await _settle()
    worker = await _wait_for(sid, 'done')
    # Its own words are kept as a partial result; the review that could not run is said so.
    assert worker.status == 'done' and worker.cut_short and worker.review['verdict'] == 'failed'
    assert (await service.get_swarm('u1', sid)).status == 'done'


def test_inline_workers_end_in_time_for_the_task_step(monkeypatch):
    import time

    from cognitrix.swarms import service

    monkeypatch.setattr(service, 'worker_timeout', lambda: 1800.0)
    live = service._Live(swarm_id='s', user_key='u', inline=True)
    live.deadline = time.monotonic() + service.INLINE_WAIT_SECONDS
    limit = service._turn_limit(live)
    assert limit <= service.INLINE_WAIT_SECONDS - service.INLINE_RESERVE_SECONDS + 1
    # A worker that starts late behind another gets what is left.
    live.deadline = time.monotonic() + 400
    assert service._turn_limit(live) <= 161
    assert service._turn_limit(service._Live(swarm_id='s', user_key='u')) == 1800.0


async def test_an_inline_worker_is_told_its_time_is_nearly_up(monkeypatch):
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.swarms import service

    live = service._Live(swarm_id='s-inline', user_key='u', inline=True)
    inbox = chat_runs.ChatRun(user_key='u', agent_id='a', session_id='x', steerable=True)
    live.inboxes['w'] = inbox
    service._LIVE['s-inline'] = live
    try:
        service._time_note(live, 's-inline', 'w', 0.2)
        await asyncio.sleep(0.25)
        assert inbox.inbox and 'nearly up' in inbox.inbox[0].content
    finally:
        service._LIVE.pop('s-inline', None)


def test_an_inline_turn_keeps_its_tool_results_and_its_own_words():
    from cognitrix.swarms import service

    session = SimpleNamespace(chat=[
        {'role': 'user', 'content': 'Run the tests'},
        {'role': 'assistant', 'content': '', 'tool_calls': [{'function': {'name': 'Bash'}}]},
        {'role': 'tool', 'content': '41 passed, 1 failed'},
    ])
    messages = service._inline_turn(session, ['Running', ' the tests'])
    work = service._transcript(messages)
    assert '41 passed, 1 failed' in work and 'Called: Bash' in work and 'Run the tests' not in work
    assert service._last_answer(messages) == 'Running the tests'
    done = SimpleNamespace(chat=[{'role': 'assistant', 'content': 'Summary: all good. Report id 7.'}])
    assert service._last_answer(service._inline_turn(done, [])) == 'Summary: all good. Report id 7.'


async def test_a_write_up_never_runs_on_the_workers_own_model(monkeypatch):
    from cognitrix import usage
    from cognitrix.providers.base import turn_llm_override, turn_reasoning_effort
    from cognitrix.swarms import service

    seen = {}
    lead_llm = SimpleNamespace(id='same-id', model='gpt-5.4')

    async def judge(swarm, why=None):
        return lead_llm

    async def ask(llm, system, prompt, failed=None):
        seen.update(llm=llm, override=turn_llm_override.get(), effort=turn_reasoning_effort.get(),
                    sink=usage.current_sink())
        return 'Summary: ok'

    monkeypatch.setattr(service, '_judge_llm', judge)
    monkeypatch.setattr(service, '_ask', ask)
    worker_model = SimpleNamespace(id='same-id', model='gpt-5.4-mini')
    t1 = turn_llm_override.set(('same-id', worker_model))
    t2 = turn_reasoning_effort.set('high')
    t3 = usage.set_sink(lambda u: None)
    try:
        swarm = SimpleNamespace(id='s', user_id='u', agent_id='a')
        worker = SimpleNamespace(name='w', brief='look')
        out = await service._salvage(swarm, worker, [{'role': 'tool', 'content': 'x'}], '', 'its time limit')
        assert out == 'Summary: ok' and seen['llm'] is lead_llm
        assert seen['override'] is None and seen['effort'] is None and seen['sink'] is None
        # The worker's own settings are back afterwards.
        assert turn_llm_override.get()[1] is worker_model and turn_reasoning_effort.get() == 'high'
    finally:
        usage.reset_sink(t3)
        turn_reasoning_effort.reset(t2)
        turn_llm_override.reset(t1)


def test_a_stopped_follow_up_never_passes_off_an_earlier_answer():
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun, SwarmWorker

    swarm = SwarmRun(user_id='u', title='T')
    silent = SwarmWorker(swarm_id='s', user_id='u', name='w', status='stopped', summary='did first assignment')
    text = service.report_text(swarm, [silent], [silent])
    assert 'What it had written when it stopped' not in text and 'An earlier turn of it gave a result' in text
    spoke = SwarmWorker(swarm_id='s', user_id='u', name='w', status='stopped', summary='did first assignment',
                        stopped_partial='checked half the second')
    text = service.report_text(swarm, [spoke], [spoke])
    assert 'What it had written when it stopped:\nchecked half the second' in text


def test_a_large_report_keeps_what_stopped_workers_wrote():
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun, SwarmWorker

    swarm = SwarmRun(user_id='u', title='T')
    done = [SwarmWorker(swarm_id='s', user_id='u', name=f'd{i}', status='done', summary='x') for i in range(11)]
    stopped = SwarmWorker(swarm_id='s', user_id='u', name='part', status='stopped', stopped_partial='Acme is $10')
    text = service.report_text(swarm, [*done, stopped], [*done, stopped], digest='merged findings')
    assert 'What stopped workers had written' in text and 'part: What it had written when it stopped:\nAcme is $10' in text
