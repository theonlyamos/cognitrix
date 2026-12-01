"""Agent test bench: example requests run on the current and a proposed setup."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from cognitrix.agents import bench
from tests.test_session_ownership_routes import _initialize_routes_db


def _agent():
    llm = SimpleNamespace(provider='anthropic', model='big', temperature=0.2, max_tokens=1000, context_window=0)
    agent = SimpleNamespace(id='a1', llm=llm, system_prompt='Be brief.')
    agent.model_copy = lambda deep=True: SimpleNamespace(
        id='a1', llm=SimpleNamespace(**vars(llm)), system_prompt=agent.system_prompt)
    return agent


def test_only_real_changes_are_tried():
    agent = _agent()
    assert bench.clean_proposed(agent, {'provider': 'anthropic', 'model': 'big', 'system_prompt': 'Be brief.'}) == {}
    assert bench.clean_proposed(agent, {'model': 'small'}) == {'model': 'small'}
    with pytest.raises(bench.BenchError):
        bench.clean_proposed(agent, {'provider': 'openai'})
    changed = bench.with_changes(agent, {'model': 'small', 'system_prompt': 'Be long.'})
    assert (changed.llm.model, changed.system_prompt) == ('small', 'Be long.')
    assert (agent.llm.model, agent.system_prompt) == ('big', 'Be brief.')


async def test_a_run_grades_each_request_on_both_setups(tmp_path, monkeypatch):
    await _initialize_routes_db(tmp_path)
    for model in bench.MODELS:
        await model._create_table_async()
    agent = _agent()
    await bench.add_case('u1', 'a1', 'What is 2 + 2?', 'Says 4.')
    await bench.add_case('u1', 'a1', 'Name a colour.', '')
    with pytest.raises(bench.BenchError):
        await bench.add_case('u1', 'a1', '   ')
    cases = await bench.cases_for('u1', 'a1')
    assert len(cases) == 2

    async def run_one(user_id, which, case):
        return {'case_id': str(case.id), 'session_id': 's', 'error': '', 'tokens': 10, 'seconds': 1.0,
                'answer': f'{which.llm.model} answer'}

    async def fake_grade(llm, case, answer):
        return (9.0, 'Good.') if answer.startswith('small') else (4.0, 'Short.')

    monkeypatch.setattr(bench, 'grade', fake_grade)
    row = bench.BenchRun(user_id='u1', agent_id='a1', started=bench.now_str(), proposed='{}', results='[]')
    await row.save()
    row = (await bench.runs_for('u1', 'a1'))[0]
    done = await bench.run(row, agent, cases, {'model': 'small'}, run_one=run_one)
    view = bench.public_run(done)
    assert view['status'] == 'done'
    assert len(view['results']) == 4
    assert view['summary']['current'] == {'requests': 2, 'passed': 0, 'mean_score': 4.0, 'tokens': 20,
                                          'seconds': 2.0, 'model': 'anthropic/big'}
    assert view['summary']['proposed']['passed'] == 2
    assert json.loads(done.results)[1]['setup'] == 'proposed'
    assert await bench.remove_case('u1', 'a1', str(cases[0].id))
    assert len(await bench.cases_for('u1', 'a1')) == 1


async def test_a_test_request_runs_like_a_chat_so_approvals_can_be_asked(tmp_path, monkeypatch):
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from tests.test_session_ownership_routes import _initialize_routes_db

    await _initialize_routes_db(tmp_path)
    seen = {}

    def background(user_key, agent, session, text, *, on_done=None, setup=None, tool_context=None, swarm_id=''):
        seen.update(user=user_key, text=text, archived=session.archived, context=tool_context)

        async def finish():
            session.chat = [{'role': 'user', 'content': text}, {'role': 'assistant', 'type': 'text', 'content': 'Done.'}]
            await session.save()
            await on_done('complete', 'Done.')

        task = asyncio.get_running_loop().create_task(finish())
        return SimpleNamespace(stop=task.cancel)

    monkeypatch.setattr(agent_chats, 'run_in_background', background)
    case = SimpleNamespace(id='c1', prompt='Send the report')
    out = await bench.run_case('user-1', SimpleNamespace(id='agent-1'), case)
    assert out['error'] == '' and out['answer'] == 'Done.'
    assert seen['text'] == 'Send the report' and seen['archived'] is True
    assert seen['context'] is None, 'the same authority as any chat of this person'
    assert await Session.get(out['session_id']) is not None
