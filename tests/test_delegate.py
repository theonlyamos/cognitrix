"""Delegate (tools/delegate.py) and the coordinator reminder (agents/coordinator.py)."""
from types import SimpleNamespace

import pytest


def _tool(name):
    return SimpleNamespace(name=name)


def _agent(name, tools=(), description='', id_=None, **kw):
    return SimpleNamespace(id=id_ or name, name=name, description=description,
                           tools=[_tool(t) for t in tools], is_sub_agent=False, **kw)


CODER = _agent('Coder', ('Read', 'Write', 'Edit', 'Bash'), 'Writes and fixes code, runs tests')
RESEARCHER = _agent('Researcher', ('Search', 'Webfetch', 'Read'), 'Researches topics across the web with sources')


def test_needs_are_covered_by_held_tool_sets():
    from cognitrix.tools.delegate import covers

    assert covers(CODER, ['code', 'edit'])
    assert not covers(CODER, ['web'])
    assert covers(RESEARCHER, ['web', 'read'])
    assert not covers(RESEARCHER, ['bash'])


def test_pick_agent_takes_the_one_whose_tools_and_words_fit():
    from cognitrix.tools.delegate import pick_agent

    agents = [RESEARCHER, CODER]
    assert pick_agent(agents, 'Fix the failing tests in the code', ['code'], exclude=set()) is CODER
    assert pick_agent(agents, 'Research topics: compare three CRMs on the web', ['web'], exclude=set()) is RESEARCHER
    # Tools fit but nothing in the job matches the agent: a temporary worker is made instead.
    assert pick_agent(agents, 'Translate a poem', ['read'], exclude=set()) is None
    # Never itself.
    assert pick_agent(agents, 'Fix the code', ['code'], exclude={'Coder'}) is None


def test_kind_comes_from_needs():
    from cognitrix.tools.delegate import kind_for

    assert kind_for(['code'], '') == 'code'
    assert kind_for(['web'], '') == 'research'
    assert kind_for(['web'], 'review') == 'review'
    assert kind_for([], '') == 'research'


@pytest.fixture
def calls(monkeypatch):
    import importlib

    mod = importlib.import_module('cognitrix.tools.delegate')
    seen = {}

    async def fake_call_agent(**kw):
        seen['call_agent'] = kw
        return SimpleNamespace(content='helper answer')

    async def fake_spawn(**kw):
        seen['spawn'] = kw
        return SimpleNamespace(content='swarm started')

    async def agents(user_id):
        return [RESEARCHER, CODER]

    monkeypatch.setattr(mod, '_call_agent', fake_call_agent)
    monkeypatch.setattr(mod, '_spawn_workers', fake_spawn)
    monkeypatch.setattr(mod, '_visible_agents', agents)
    return seen


async def _delegate(**kw):
    from cognitrix.tools.delegate import delegate

    result = await delegate.run(**kw)
    return result.content if hasattr(result, 'content') else result


async def test_delegate_hands_to_the_fitting_saved_agent(calls):
    text = await _delegate(job='Fix the failing tests in the code under src/', needs=['code'],
                           share_folders=['primary'], parent=_agent('Main'))
    assert 'Coder' in text and 'helper answer' in text
    assert calls['call_agent']['name'] == 'Coder'
    assert calls['call_agent']['mode'] == 'handoff'
    # Nothing is shared: the helper works in the caller's folders as it is.
    assert 'share_folders' not in calls['call_agent']


async def test_delegate_makes_a_temporary_worker_when_nobody_fits(calls):
    text = await _delegate(job='Translate this poem into Twi. Send back the translation.', needs=['read'],
                           parent=_agent('Main'))
    assert 'temporary worker' in text
    worker = calls['spawn']['workers'][0]
    assert worker['brief'].startswith('Translate') and worker['kind'] == 'research'
    assert worker['tools'] == ['read'] and worker['may_edit'] is False
    assert 'call_agent' not in calls


async def test_delegate_to_a_named_agent(calls):
    await _delegate(job='Review this plan', agent='Researcher', mode='wait', parent=_agent('Main'))
    assert calls['call_agent']['name'] == 'Researcher' and calls['call_agent']['mode'] == 'wait'


async def test_delegate_refuses_in_task_runs_and_without_a_job(calls):
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    assert 'sees nothing else' in str(await _delegate(job='  ', parent=_agent('Main')))
    token = set_execution_context(ToolExecutionContext(run_id='r1'))
    try:
        assert 'yourself' in str(await _delegate(job='Fix the code', parent=_agent('Main')))
    finally:
        from cognitrix.tools.utils import reset_execution_context
        reset_execution_context(token)
    assert not calls


def test_helpers_never_get_delegate():
    from cognitrix.swarms.tool_sets import select

    lead = [_tool('Delegate'), _tool('Read'), _tool('Spawn Workers')]
    got, _ = select(lead, ['all'])
    assert [t.name for t in got] == ['Read']


def test_delegate_is_always_loaded_and_low_risk():
    from cognitrix.tools.code_mode import CORE_TOOL_NAMES

    assert {'delegate', 'list agents', 'create agent'} <= CORE_TOOL_NAMES


def test_coordinator_nudge(monkeypatch):
    from cognitrix.agents import coordinator

    main = _agent('Main', ('Delegate', 'Write'), all_tools=True)
    plain = _agent('Plain', ('Write',), all_tools=False)
    calls = [{'function': {'name': 'write'}}, {'name': 'Read'}, {'function': {'name': 'Bash'}}]
    assert coordinator.doing_calls(calls) == 2

    monkeypatch.setattr(coordinator, 'style', lambda: 'balanced')
    assert coordinator.nudge(main, 2) == ''
    assert 'Delegate' in coordinator.nudge(main, 3)
    assert coordinator.nudge(plain, 9) == ''
    monkeypatch.setattr(coordinator, 'style', lambda: 'strict')
    assert coordinator.nudge(main, 1)
    monkeypatch.setattr(coordinator, 'style', lambda: 'off')
    assert coordinator.nudge(main, 9) == ''


def test_new_prompt_says_look_yourself_hand_over_the_doing():
    from cognitrix.agents.templates import _EARLIER_DEFAULT_PROMPTS, default_assistant_prompt, upgraded_default_prompt

    prompt = default_assistant_prompt('Ada')
    assert 'Delegate' in prompt and 'take initiative' in prompt
    assert 'messages to people they haven\'t written to before' in prompt
    # The wording it replaces still upgrades untouched assistants.
    previous = _EARLIER_DEFAULT_PROMPTS[-1].replace('{user_name}', 'Ada')
    assert upgraded_default_prompt(previous) == prompt


async def test_temporary_worker_works_in_the_callers_folders(calls, monkeypatch, tmp_path):
    import importlib

    from cognitrix.common.folders import Folder
    from cognitrix.tools.utils import (
        ToolExecutionContext,
        current_execution_context,
        reset_execution_context,
        set_execution_context,
    )

    mod = importlib.import_module('cognitrix.tools.delegate')
    home = tmp_path / 'home'
    home.mkdir()
    seen = {}

    async def spawn(**kw):
        seen['folders'] = current_execution_context().folders
        seen['workers'] = kw['workers']
        return SimpleNamespace(content='swarm started')

    monkeypatch.setattr(mod, '_spawn_workers', spawn)
    token = set_execution_context(ToolExecutionContext(
        user_id='u1', folders=(Folder(str(home), 'write', 'Home', True),)))
    try:
        await _delegate(job='Translate the readme here. Send back the file name.', needs=['edit'],
                        parent=_agent('Main'))
    finally:
        reset_execution_context(token)
    assert [(str(f.root), f.writable) for f in seen['folders']] == [(str(home.resolve()), True)]
    assert seen['workers'][0]['may_edit'] is True


async def test_parts_become_one_swarm(calls):
    text = await _delegate(job='Ship the export feature', needs=['code'], parent=_agent('Main'), parts=[
        'Write the exporter in src/export.py',
        {'brief': 'Write its tests', 'agent': 'Coder', 'depends_on': ['part 1']},
        '',
    ])
    assert '2 parts' in text and 'swarm started' in text
    first, second = calls['spawn']['workers']
    assert first == {'brief': 'Write the exporter in src/export.py', 'name': 'part 1', 'tools': ['code'],
                     'kind': 'code', 'may_edit': True}
    assert second['role'] == 'Coder' and second['depends_on'] == ['part 1'] and 'agent' not in second
    assert calls['spawn']['title'] == 'Ship the export feature'
    assert 'call_agent' not in calls


async def test_chat_device_and_project_go_to_their_engines(calls, monkeypatch):
    import importlib

    mod = importlib.import_module('cognitrix.tools.delegate')
    seen = {}

    def engine(name):
        async def run(**kw):
            seen[name] = kw
            return SimpleNamespace(content=f'{name} ok')
        return run

    for name in ('_start_chat', '_run_on_device', '_start_project_chat'):
        monkeypatch.setattr(mod, name, engine(name))
    main = _agent('Main')

    assert 'chat of its own' in await _delegate(job='Plan the launch with me', mode='chat', agent='Researcher',
                                                 parent=main)
    assert seen['_start_chat'] == {'message': 'Plan the launch with me', 'agent': 'Researcher', 'parent': main}
    assert 'that device' in await _delegate(job='Build the installer', device='Home PC', parent=main)
    assert seen['_run_on_device']['device'] == 'Home PC' and seen['_run_on_device']['task'] == 'Build the installer'
    assert await _delegate(device='?', parent=main) == '_run_on_device ok'
    assert seen['_run_on_device'] == {'task': '', 'device': '', 'parent': main}
    assert 'into the project' in await _delegate(job='Fix the login bug', project='Website', parent=main)
    assert seen['_start_project_chat']['project'] == 'Website'
    assert not calls
