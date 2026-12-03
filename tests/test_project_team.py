"""Project team: a project chat's agent plans a feature for the project's
agents, the person starts the plan, and the workers run in the project."""
import pytest
from fastapi import HTTPException

from tests.test_swarms import (  # noqa: F401
    AGENTS,
    BOSS,
    RESEARCHER,
    _agent,
    _call,
    _lead,
    _settle,
    _swarm_id,
    db,
    world,
)

CODER = _agent('a-code', 'Coder', description='Writes and fixes code.')
OUTSIDER = _agent('a-out', 'Outsider')


@pytest.fixture
def team(monkeypatch, world):  # noqa: F811
    monkeypatch.setitem(AGENTS, CODER.id, CODER)
    monkeypatch.setitem(AGENTS, OUTSIDER.id, OUTSIDER)
    return world


async def _project(agents=(BOSS, RESEARCHER, CODER), user='u1'):
    from cognitrix.projects.models import Project

    row = Project(user_id=user, name='Checkout', agents=[a.id for a in agents])
    await row.save()
    return row


async def _team_lead(project, **kw):
    return await _lead(project_id=str(project.id), project_team=True, **kw)


async def test_the_lead_plans_with_project_agents_and_nothing_runs(db, team):  # noqa: F811
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    outcome = await _call(spawn_workers, title='Apple Pay', plan=True, review=True, workers=[
        {'name': 'api', 'brief': 'add the endpoint', 'role': 'coder', 'may_edit': True},
        {'name': 'docs', 'brief': 'write the docs', 'role': 'Researcher', 'depends_on': ['api']},
        {'name': 'check', 'brief': 'check it all', 'role': 'self', 'depends_on': ['api', 'docs']},
    ])
    sid = _swarm_id(outcome)
    assert 'Nothing runs yet' in outcome.text and 'api: Coder' in outcome.text
    await _settle()
    swarm = await service.get_swarm('u1', sid)
    workers = await service.workers_of(sid)
    assert swarm.status == 'planned' and swarm.project_id == str(project.id)
    assert [(w.name, w.agent_id, w.role, w.status) for w in workers] == [
        ('api', CODER.id, 'Coder', 'queued'),
        ('docs', RESEARCHER.id, 'Researcher', 'queued'),
        ('check', BOSS.id, '', 'queued'),
    ]
    assert team.turns == []
    public = await service.public_swarm(swarm)
    assert public['status'] == 'planned'
    assert [c['name'] for c in public['team']] == ['Boss', 'Researcher', 'Coder']
    assert public['team'][0]['lead'] is True


async def test_only_project_agents_can_be_workers(db, team):  # noqa: F811
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    outcome = await _call(spawn_workers, plan=True, workers=[{'brief': 'x', 'role': 'Outsider'}])
    assert outcome.status != 'success'
    assert 'not an agent of this project' in outcome.text and 'Coder' in outcome.text
    # With Team turned off (it is on by default) any agent or made-up role still works.
    await _lead(project_id=str(project.id), project_team=False)
    outcome = await _call(spawn_workers, plan=True, workers=[{'brief': 'x', 'role': 'Outsider'}])
    assert outcome.status == 'success'


async def test_start_with_changes_runs_the_workers_in_the_project(db, team, monkeypatch):  # noqa: F811
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    contexts = {}
    original_run = agent_chats.run_in_background

    def spy(user_key, agent, session, text, **kw):
        contexts[str(session.id)] = kw.get('tool_context')
        return original_run(user_key, agent, session, text, **kw)

    monkeypatch.setattr(agent_chats, 'run_in_background', spy)

    async def is_pc(user_key, device_id):
        return device_id == 'pc-1'

    monkeypatch.setattr(service, '_is_pc', is_pc)
    project = await _project()
    lead = await _team_lead(project, computer='pc-1')
    sid = _swarm_id(await _call(spawn_workers, title='Apple Pay', plan=True, workers=[
        {'name': 'api', 'brief': 'add the endpoint', 'role': 'Coder', 'may_edit': True},
        {'name': 'docs', 'brief': 'write the docs', 'role': 'Researcher', 'depends_on': ['api']},
        {'name': 'extra', 'brief': 'something not needed', 'role': 'Coder', 'depends_on': ['api']},
    ]))
    with pytest.raises(service.SwarmError):
        await service.begin_plan('u1', sid, [{'name': 'api', 'role': 'Outsider'}])
    await service.begin_plan('u1', sid, [
        {'name': 'docs', 'role': 'Coder', 'brief': 'write the docs page'},
        {'name': 'extra', 'remove': True},
    ])
    await _settle()
    swarm = await service.get_swarm('u1', sid)
    workers = await service.workers_of(sid)
    assert swarm.status == 'done'
    assert [(w.name, w.agent_id, w.status) for w in workers] == [('api', CODER.id, 'done'), ('docs', CODER.id, 'done')]
    assert workers[1].brief == 'write the docs page'
    for w in workers:
        chat = await Session.get(w.chat_id)
        assert chat.project_id == str(project.id) and not chat.project_team
    # The editor works on the lead's PC; the reader only looks at it, read only.
    editor, reader = workers
    assert (await Session.get(editor.chat_id)).computer == 'pc-1'
    assert not contexts[editor.chat_id].device_read_only
    assert not (await Session.get(reader.chat_id)).computer
    assert contexts[reader.chat_id].device == 'pc-1' and contexts[reader.chat_id].device_read_only
    assert contexts[reader.chat_id].read_only and not contexts[editor.chat_id].read_only
    report = [t[2] for t in team.turns if t[0] == str(lead.id)]
    assert len(report) == 1 and '2 of 2 done' in report[0]
    with pytest.raises(service.SwarmError):
        await service.begin_plan('u1', sid)


async def test_added_work_must_go_to_a_project_agent(db, team):  # noqa: F811
    import asyncio

    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    team.gate = asyncio.Event()
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[{'name': 'a', 'brief': 'a', 'role': 'Coder'}]))
    await service.begin_plan('u1', sid)
    with pytest.raises(service.SwarmError, match='not an agent of this project'):
        await service.add_workers('u1', sid, service.parse_specs([{'brief': 'b', 'role': 'Outsider'}]), added_by='a')
    rows = await service.add_workers('u1', sid, service.parse_specs([{'brief': 'b', 'role': 'researcher'}]), added_by='a')
    assert rows[0].agent_id == RESEARCHER.id and rows[0].role == 'Researcher'
    team.gate.set()
    await _settle()


async def test_dropping_a_plan_runs_nothing(db, team):  # noqa: F811
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[{'brief': 'a', 'role': 'Coder'}]))
    swarm = await service.stop_swarm('u1', sid, reason='Stopped by you.')
    await _settle()
    assert swarm.status == 'stopped' and swarm.stop_reason == 'You dropped this plan.'
    assert [w.status for w in await service.workers_of(sid)] == ['stopped']
    assert team.turns == []
    with pytest.raises(service.SwarmError):
        await service.begin_plan('u1', sid)
    with pytest.raises(service.SwarmError):
        await service.begin_plan('u1', 'missing')


async def test_a_plan_keeps_at_least_one_part(db, team):  # noqa: F811
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[{'name': 'a', 'brief': 'a', 'role': 'Coder'}]))
    with pytest.raises(service.SwarmError):
        await service.begin_plan('u1', sid, [{'name': 'a', 'remove': True}])
    assert (await service.get_swarm('u1', sid)).status == 'planned'


def test_team_note_and_roles():
    from cognitrix.projects.team import can_lead, role_for, team_note

    project = type('P', (), {'name': 'Checkout'})()
    agents = [BOSS, CODER]
    note = team_note(project, agents, BOSS)
    assert '- Boss (you)' in note and '- Coder: Writes and fixes code.' in note and 'plan=true' in note
    assert role_for(agents, BOSS, 'CODER') == ('Coder', '')
    assert role_for(agents, BOSS, '') == ('self', '')
    assert role_for(agents, BOSS, 'Nobody')[1].startswith('"Nobody" is not an agent')
    assert can_lead(project, agents) and not can_lead(project, agents[:1]) and not can_lead(None, agents)


async def test_team_switch_route(db, team):  # noqa: F811
    from cognitrix.api.routes import projects as routes
    from cognitrix.sessions.base import Session

    project = await _project()
    lead = await _lead(project_id=str(project.id))
    lone = await _lead()
    ctx = object()

    async def load(session_id, _ctx):
        return None, await Session.get(session_id)

    import cognitrix.api.routes.sessions as sessions_routes

    original = sessions_routes._load_authorized_session
    sessions_routes._load_authorized_session = load
    original_owner = routes._owner
    routes._owner = lambda _ctx: 'u1'
    try:
        # On by default in a project chat with a team; turning it off sticks.
        view = await routes.chat_team(str(lead.id), ctx)
        assert view['available'] and view['on'] and len(view['team']) == 3
        view = await routes.set_chat_team(str(lead.id), routes.TeamBody(on=False), ctx)
        assert not view['on'] and (await Session.get(str(lead.id))).project_team is False
        view = await routes.chat_team(str(lead.id), ctx)
        assert not view['on']
        view = await routes.set_chat_team(str(lead.id), routes.TeamBody(on=True), ctx)
        assert view['on'] and (await Session.get(str(lead.id))).project_team
        with pytest.raises(HTTPException):
            await routes.set_chat_team(str(lone.id), routes.TeamBody(on=True), ctx)
    finally:
        sessions_routes._load_authorized_session = original
        routes._owner = original_owner


async def test_editors_in_one_folder_work_at_once_and_take_a_file_in_turns(db, team):  # noqa: F811
    import asyncio

    from cognitrix.common import file_turns
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    team.gate = asyncio.Event()
    project = await _project()
    await _team_lead(project, run_in_sandbox=True)
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[
        {'name': 'api', 'brief': 'add the endpoint', 'role': 'Coder', 'may_edit': True},
        {'name': 'ui', 'brief': 'add the button', 'role': 'Researcher', 'may_edit': True},
    ]))
    await service.begin_plan('u1', sid)
    await asyncio.sleep(0.05)
    # Both editors run at the same time in the shared folder.
    assert team.active == 2
    live = service._LIVE[sid]

    # The same file is taken in turns; other files are free.
    token = file_turns.current.set((f'swarm:{sid}', 'api'))
    try:
        assert await service.claim_file('/w/app/pay.py') == ''
    finally:
        file_turns.current.reset(token)
    token = file_turns.current.set((f'swarm:{sid}', 'ui'))
    try:
        assert await service.claim_file('/w/app/Checkout.tsx') == ''
        busy = await service.claim_file('/w/app/pay.py', wait=0)
        assert '"api" is still changing /w/app/pay.py' in busy
        # Once api is no longer working, ui may take the file.
        live.runs.pop('api')
        assert await service.claim_file('/w/app/pay.py', wait=0) == ''
    finally:
        file_turns.current.reset(token)
    # A turn outside a swarm is never held up.
    assert await service.claim_file('/w/app/pay.py', wait=0) == ''
    team.gate.set()
    await _settle()


async def test_team_members_answering_together_take_a_file_in_turns():
    import asyncio

    from cognitrix.common import file_turns

    group = 'team:chat-1'
    started, release = asyncio.Event(), asyncio.Event()

    async def first():
        async with file_turns.editing(group, 'Coder'):
            assert await file_turns.claim_file('/w/a.py') == ''
            started.set()
            await release.wait()

    async def second():
        await started.wait()
        async with file_turns.editing(group, 'Tester'):
            assert await file_turns.claim_file('/w/b.py') == ''
            assert '"Coder" is still changing /w/a.py' in await file_turns.claim_file('/w/a.py', wait=0)
            waiting = asyncio.ensure_future(file_turns.claim_file('/w/a.py', wait=5))
            await asyncio.sleep(0.05)
            assert not waiting.done()
            release.set()
            assert await waiting == ''

    await asyncio.wait_for(asyncio.gather(first(), second()), 10)
    assert group not in file_turns._ACTIVE and group not in file_turns._CLAIMS


async def test_a_waiter_goes_on_the_moment_the_holder_hands_the_file_over():
    import asyncio
    import time

    from cognitrix.common import file_turns
    from cognitrix.tools.swarm import done_with_files

    group = 'team:chat-2'
    held, release = asyncio.Event(), asyncio.Event()
    notes = []

    async def holder():
        async with file_turns.editing(group, 'Coder'):
            assert await file_turns.claim_file('/w/a.py') == ''
            assert await file_turns.claim_file('/w/c.py') == ''
            held.set()
            await release.wait()
            # The waiter's ask comes with the holder's next tool result.
            notes.append(file_turns.with_notes('Wrote b.py'))
            out = (await done_with_files.run(files=['/w/a.py'])).outcome
            assert 'Handed over 1 file' in out.text
            await asyncio.sleep(0.3)
            assert file_turns.held() == [file_turns._key('/w/c.py')]

    async def waiter():
        await held.wait()
        async with file_turns.editing(group, 'Tester'):
            asyncio.get_running_loop().call_later(0.05, release.set)
            start = time.monotonic()
            assert await file_turns.claim_file('/w/a.py', wait=30) == ''
            # Handed over while Coder is still working: no waiting out a timer.
            assert time.monotonic() - start < 1

    await asyncio.wait_for(asyncio.gather(holder(), waiter()), 10)
    assert '"Tester" is waiting to change /w/a.py' in notes[0] and 'Done With Files' in notes[0]
    assert notes[0].startswith('Wrote b.py')


async def test_two_agents_waiting_for_each_other_are_told_at_once():
    import asyncio

    from cognitrix.common import file_turns

    group = 'team:chat-3'
    both = asyncio.Event()
    a_waits = asyncio.Event()

    async def a():
        async with file_turns.editing(group, 'A'):
            assert await file_turns.claim_file('/w/1.py') == ''
            both.set()
            task = asyncio.ensure_future(file_turns.claim_file('/w/2.py', wait=30))
            await asyncio.sleep(0.05)
            a_waits.set()
            assert await task == ''

    async def b():
        async with file_turns.editing(group, 'B'):
            await both.wait()
            assert await file_turns.claim_file('/w/2.py') == ''
            await a_waits.wait()
            answer = await file_turns.claim_file('/w/1.py', wait=30)
            assert '"A" wait for each other' in answer and 'a file you hold' in answer
            await file_turns.done_with(['/w/2.py'])

    await asyncio.wait_for(asyncio.gather(a(), b()), 10)


async def test_a_swarm_holder_is_told_in_its_running_turn(db, team):  # noqa: F811
    import asyncio

    from cognitrix.common import file_turns
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    team.gate = asyncio.Event()
    project = await _project()
    await _team_lead(project)
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[
        {'name': 'api', 'brief': 'a', 'role': 'Coder', 'may_edit': True},
        {'name': 'ui', 'brief': 'b', 'role': 'Researcher', 'may_edit': True},
    ]))
    await service.begin_plan('u1', sid)
    await asyncio.sleep(0.05)
    steered = []
    run = service._LIVE[sid].runs['api']
    run.steer = lambda text, source='': steered.append(text) or 'ok'
    group = f'swarm:{sid}'
    token = file_turns.current.set((group, 'api'))
    try:
        assert await file_turns.claim_file('/w/pay.py') == ''
    finally:
        file_turns.current.reset(token)
    token = file_turns.current.set((group, 'ui'))
    try:
        waiting = asyncio.ensure_future(file_turns.claim_file('/w/pay.py', wait=30))
        await asyncio.sleep(0.05)
        assert steered and '"ui" is waiting to change /w/pay.py' in steered[0]
        # api's turn ends: its files are free and ui goes on.
        team.gate.set()
        assert await asyncio.wait_for(waiting, 5) == ''
    finally:
        file_turns.current.reset(token)
    await _settle()


def _tool_agent(name, monkeypatch):
    from cognitrix.agents.base import AgentManager
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.tools.base import ToolManager

    tools = [ToolManager.get_by_name(n) for n in ('Read', 'Write', 'Edit')]
    agent = Agent(name=name, llm=LLM(provider='openai', api_key='k-1234567890', model='m'), tools=tools,
                  system_prompt='s')
    manager = AgentManager(agent)

    async def approve(**_kwargs):
        return type('A', (), {'approved': True, 'cached': True, 'error': None})()

    # Patched for this test only: the gate can be shared with other tests.
    monkeypatch.setattr(manager.approval_gate, 'check_approval', approve)
    return manager


async def _tool(manager, name, **arguments):
    out = await manager.call_tools([{'name': name, 'tool_call_id': 'c1', 'arguments': arguments}], interface='cli')
    return str(out)


async def test_a_whole_file_write_from_an_old_read_is_refused(tmp_path, monkeypatch):
    """Two editors read a list and each add a line with a whole-file Write:
    the second is told to read again instead of wiping the first's line."""
    import asyncio

    from cognitrix.common import file_turns
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'tools_root', str(tmp_path))
    monkeypatch.chdir(tmp_path)
    target = tmp_path / 'list.md'
    target.write_text('milk\n')
    coder, tester = _tool_agent('Coder', monkeypatch), _tool_agent('Tester', monkeypatch)
    group = 'team:chat-stale'
    both_read, coder_wrote = asyncio.Event(), asyncio.Event()

    async def first():
        async with file_turns.editing(group, 'Coder'):
            await _tool(coder, 'Read', file_path=str(target))
            await both_read.wait()
            await _tool(coder, 'Write', file_path=str(target), content='milk\neggs\n')
            coder_wrote.set()
            await asyncio.sleep(0.1)

    async def second():
        async with file_turns.editing(group, 'Tester'):
            # The same file by a relative path: one file, one claim.
            await _tool(tester, 'Read', file_path='list.md')
            both_read.set()
            await coder_wrote.wait()
            refused = await _tool(tester, 'Write', file_path='list.md', content='milk\nbread\n')
            assert 'changed list.md after you last read it' in refused
            assert target.read_text() == 'milk\neggs\n'
            await _tool(tester, 'Read', file_path='list.md')
            await _tool(tester, 'Write', file_path='list.md', content='milk\neggs\nbread\n')

    await asyncio.wait_for(asyncio.gather(first(), second()), 10)
    assert target.read_text() == 'milk\neggs\nbread\n'


async def test_a_waiting_editor_does_not_block_the_file_holder(tmp_path, monkeypatch):
    """B waits for A's file outside the per-path lock, so A can keep writing."""
    import asyncio
    import time

    from cognitrix.common import file_turns
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'tools_root', str(tmp_path))
    target = tmp_path / 'log.txt'
    a, b = _tool_agent('A', monkeypatch), _tool_agent('B', monkeypatch)
    group = 'team:chat-lock'
    a_has_it, b_waits = asyncio.Event(), asyncio.Event()

    async def holder():
        async with file_turns.editing(group, 'A'):
            await _tool(a, 'Write', file_path=str(target), content='one\n', append=True)
            a_has_it.set()
            await b_waits.wait()
            await asyncio.sleep(0.2)  # B is waiting now
            start = time.monotonic()
            await _tool(a, 'Write', file_path=str(target), content='two\n', append=True)
            assert time.monotonic() - start < 2
            await file_turns.done_with([str(target)])

    async def waiter():
        await a_has_it.wait()
        async with file_turns.editing(group, 'B'):
            b_waits.set()
            await _tool(b, 'Write', file_path=str(target), content='three\n', append=True)

    await asyncio.wait_for(asyncio.gather(holder(), waiter()), 10)
    assert target.read_text() == 'one\ntwo\nthree\n'


async def test_a_plan_shows_only_when_whole_and_start_can_be_retried(db, team, monkeypatch):  # noqa: F811
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    lead = await _team_lead(project)
    seen_while_saving = []
    original = service._add_rows

    async def add_rows(swarm, *a, **kw):
        out = await original(swarm, *a, **kw)
        seen_while_saving.append(await service.swarms_for_chat('u1', str(lead.id)))
        return out

    monkeypatch.setattr(service, '_add_rows', add_rows)
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[
        {'name': 'api', 'brief': 'add it', 'role': 'Coder'}, {'name': 'docs', 'brief': 'write it', 'role': 'Researcher'}]))
    assert seen_while_saving == [[]]
    assert [s.id for s in await service.swarms_for_chat('u1', str(lead.id))] == [sid]

    # Start fails after leaving a part out; the same request goes through again.
    real_update = SwarmRun.update_one
    calls = {'n': 0}

    async def flaky(query, changes, *a, **kw):
        if changes.get('status') == 'running' and not calls['n']:
            calls['n'] += 1
            raise RuntimeError('database went away')
        return await real_update(query, changes, *a, **kw)

    monkeypatch.setattr(SwarmRun, 'update_one', flaky)
    request = [{'name': 'docs', 'remove': True}]
    with pytest.raises(RuntimeError):
        await service.begin_plan('u1', sid, request)
    assert (await service.get_swarm('u1', sid)).status == 'planned'
    await service.begin_plan('u1', sid, request)
    await _settle()
    assert [w.name for w in await service.workers_of(sid)] == ['api']


async def test_start_checks_the_team_and_settings_of_now(db, team):  # noqa: F811
    from cognitrix.projects.models import Project
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[
        {'name': 'api', 'brief': 'add it', 'role': 'Coder'}, {'name': 'docs', 'brief': 'write it', 'role': 'Researcher'}]))
    # Coder leaves the project while the plan waits: its part needs someone else.
    await Project.update_one({'id': project.id}, {'agents': [BOSS.id, RESEARCHER.id]})
    with pytest.raises(service.SwarmError) as left:
        await service.begin_plan('u1', sid)
    assert left.value.code == 'not_in_team'
    # Swarms turned off while it waits: it does not start.
    await service.save_settings('u1', {'enabled': False})
    with pytest.raises(service.SwarmError) as off:
        await service.begin_plan('u1', sid, [{'name': 'api', 'agent_id': RESEARCHER.id}])
    assert off.value.code == 'swarms_off'
    await service.save_settings('u1', {'enabled': True})
    await service.begin_plan('u1', sid, [{'name': 'api', 'agent_id': RESEARCHER.id}])
    await _settle()
    assert {w.agent_id for w in await service.workers_of(sid)} == {RESEARCHER.id}
    # Drop only works on a plan: it never stops a started swarm.
    with pytest.raises(service.SwarmError) as started:
        await service.drop_plan('u1', sid)
    assert started.value.code == 'not_planned'


async def test_no_plans_in_task_runs_and_no_team_without_a_team(db, team):  # noqa: F811
    from cognitrix.projects.models import Project
    from cognitrix.tools.swarm import spawn_workers
    from cognitrix.tools.utils import ToolExecutionContext, set_execution_context

    project = await _project()
    await _team_lead(project)
    await Project.update_one({'id': project.id}, {'agents': [BOSS.id]})
    shrunk = await _call(spawn_workers, workers=[{'brief': 'x', 'role': 'Outsider'}])
    assert shrunk.status != 'success' and 'fewer than two agents' in shrunk.text

    set_execution_context(ToolExecutionContext(user_id='u1', agent_id=BOSS.id, task_id='t1', run_id='r1'))
    out = await _call(spawn_workers, plan=True, workers=[{'brief': 'a'}, {'brief': 'b'}])
    assert out.status != 'success' and 'Nothing was started' in out.text
    assert team.turns == []


def test_a_look_only_worker_cannot_change_the_shared_sandbox(monkeypatch):
    from cognitrix.common import sandbox_work as sw
    from cognitrix.tools import misc
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    monkeypatch.setattr(sw, 'for_turn', lambda: object())
    token = set_execution_context(ToolExecutionContext(user_id='u1', sandbox=True, read_only=True))
    try:
        assert misc._sandbox(changes=True) == misc.READ_ONLY_REFUSAL
        assert misc._sandbox() is not None and misc._sandbox() != misc.READ_ONLY_REFUSAL
        reset_execution_context(token)
        token = set_execution_context(ToolExecutionContext(user_id='u1', sandbox=True))
        assert misc._sandbox(changes=True) != misc.READ_ONLY_REFUSAL
    finally:
        reset_execution_context(token)


async def test_three_agents_waiting_in_a_circle_and_two_agents_with_one_name():
    import asyncio

    from cognitrix.common import file_turns

    group = 'team:chat-circle'
    ready = asyncio.Event()
    holds = {'a1': '/c/1.py', 'a2': '/c/2.py', 'a3': '/c/3.py'}
    got = []

    async def agent(me, wants, start):
        async with file_turns.editing(group, me, 'Editor'):
            assert await file_turns.claim_file(holds[me]) == ''
            if len(file_turns._CLAIMS.get(group, {})) == 3:
                ready.set()
            await ready.wait()
            await asyncio.sleep(start)
            answer = await file_turns.claim_file(wants, wait=30)
            got.append((me, answer))
            await file_turns.done_with()

    # Same name, different agents: separate owners.
    await asyncio.wait_for(asyncio.gather(
        agent('a1', '/c/2.py', 0), agent('a2', '/c/3.py', 0.05), agent('a3', '/c/1.py', 0.1)), 10)
    told = [answer for _, answer in got if answer]
    assert len(told) == 1 and 'wait for each other' in told[0] and '"Editor"' in told[0]


def test_notes_reach_a_local_tool_result():
    from cognitrix.common import file_turns
    from cognitrix.tools.utils import ToolCallResult, ToolOutcome

    token = file_turns.current.set(('team:chat-note', 'a1'))
    try:
        file_turns._NOTES[('team:chat-note', 'a1')] = ['"Tester" is waiting to change x.py']
        result = ToolCallResult(tool_name='read', content='hello', outcome=ToolOutcome.success('hello'))
        noted = file_turns.with_notes(result)
        assert 'Tester' in noted.content and 'Tester' in noted.outcome.text
        assert not file_turns._NOTES.get(('team:chat-note', 'a1'))
    finally:
        file_turns.current.reset(token)


async def test_a_narrow_edit_does_not_make_an_old_read_current(tmp_path, monkeypatch):
    """Review #3: A read v0, B changed it, A made a narrow Edit (it never saw
    B's line), so A's whole-file Write would still undo B's change."""
    from cognitrix.common import file_turns
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'tools_root', str(tmp_path))
    target = tmp_path / 'list.md'
    target.write_text('milk\n')
    a, b = _tool_agent('A', monkeypatch), _tool_agent('B', monkeypatch)
    group = 'team:chat-narrow'
    async with file_turns.editing(group, 'Keeper'):  # keeps the group's record
        async with file_turns.editing(group, 'A'):
            await _tool(a, 'Read', file_path=str(target))
        async with file_turns.editing(group, 'B'):
            await _tool(b, 'Read', file_path=str(target))
            await _tool(b, 'Edit', file_path=str(target), old_string='milk\n', new_string='milk\neggs\n')
        async with file_turns.editing(group, 'A'):
            await _tool(a, 'Edit', file_path=str(target), old_string='milk', new_string='oat milk')
            refused = await _tool(a, 'Write', file_path=str(target), content='oat milk\nbread\n')
            assert 'changed list.md after you last read it' in refused or 'changed by others' in refused
            assert target.read_text() == 'oat milk\neggs\n'
            await _tool(a, 'Read', file_path=str(target))
            await _tool(a, 'Write', file_path=str(target), content='oat milk\neggs\nbread\n')
    assert target.read_text() == 'oat milk\neggs\nbread\n'


def test_claim_keys_on_a_paired_pc_and_in_the_sandbox(monkeypatch):
    from types import SimpleNamespace

    from cognitrix.common import file_turns
    from cognitrix.common import sandbox_work as sw
    from cognitrix.projects import context
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    # A paired PC: a relative path starts in the project's first folder there.
    token = set_execution_context(ToolExecutionContext(user_id='u1', device='pc-1'))
    project = context.set_project(context.TurnProject(id='p1', user_id='u1', name='P',
                                                      pc_folders=('C:\\Code\\Shop',)))
    try:
        relative = file_turns.file_key('src\\App.ts')
        assert relative == file_turns.file_key('c:/code/shop/src/app.ts')
        assert relative.startswith('pc:pc-1:') and 'home/user' not in relative
    finally:
        context.reset(project)
        reset_execution_context(token)

    # The sandbox: a chat folder's copy and the folder itself are one file.
    folder = SimpleNamespace(path='/srv/shop')
    ws = SimpleNamespace(root=sw.SANDBOX_WORK_ROOT + '/u1', project_for=lambda f, copy=False: 'shop')
    monkeypatch.setattr(sw, 'for_turn', lambda: ws)
    monkeypatch.setattr(sw, 'chat_folders', lambda: [folder])
    monkeypatch.setattr(sw, '_host_inside', lambda raw, f: raw if raw.startswith(f.path + '/') else None)
    host = file_turns.file_key('/srv/shop/a.py')
    assert host == file_turns.file_key(ws.root + '/shop/a.py') == file_turns.file_key('shop/a.py')
    assert host.startswith('sandbox:host:')
    assert file_turns.file_key(ws.root + '/other/a.py') != host


async def test_two_starts_or_a_start_and_a_drop_run_a_plan_once(db, team, monkeypatch):  # noqa: F811
    """Review #3: two server processes each read "planned"; only the one whose
    claim in the database goes through starts anything."""
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[{'name': 'api', 'brief': 'add it', 'role': 'Coder'}]))
    stale = await SwarmRun.get(sid)  # what the other process read
    await service.begin_plan('u1', sid)
    await _settle()
    turns = len(team.turns)
    assert turns >= 1
    real_get = SwarmRun.get

    async def old_read(swarm_id, *a, **kw):
        return stale if str(swarm_id) == sid else await real_get(swarm_id, *a, **kw)

    monkeypatch.setattr(SwarmRun, 'get', old_read)
    service._LIVE.pop(sid, None)
    with pytest.raises(service.SwarmError) as twice:
        await service.begin_plan('u1', sid)
    assert twice.value.code == 'not_planned'
    with pytest.raises(service.SwarmError) as dropped:
        await service.drop_plan('u1', sid)
    assert dropped.value.code == 'not_planned'
    monkeypatch.setattr(SwarmRun, 'get', real_get)
    await _settle()
    assert len(team.turns) == turns
    assert (await service.get_swarm('u1', sid)).status != 'stopped'


async def test_a_retried_start_drops_waits_on_parts_left_out(db, team, monkeypatch):  # noqa: F811
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmWorker
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[
        {'name': 'api', 'brief': 'add it', 'role': 'Coder'},
        {'name': 'docs', 'brief': 'write it', 'role': 'Researcher', 'depends_on': ['api']}]))
    real = SwarmWorker.update_one
    calls = {'n': 0}

    async def flaky(query, changes, *a, **kw):
        if 'depends_on' in changes and not calls['n']:
            calls['n'] += 1
            raise RuntimeError('database went away')
        return await real(query, changes, *a, **kw)

    monkeypatch.setattr(SwarmWorker, 'update_one', flaky)
    request = [{'name': 'api', 'remove': True}]
    with pytest.raises(RuntimeError):
        await service.begin_plan('u1', sid, request)
    # api is gone already; the retry no longer finds it in the request.
    await service.begin_plan('u1', sid, request)
    await _settle()
    docs = await service.find_worker(sid, 'docs')
    assert docs.depends_on == [] and docs.status == 'done'


async def test_start_up_leaves_a_plan_being_written_alone(db, team, monkeypatch):  # noqa: F811
    from datetime import datetime, timedelta

    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun, SwarmWorker

    fresh = SwarmRun(user_id='u1', status='drafting', title='being written', started_at=service.now_iso())
    await fresh.save()
    await SwarmWorker(user_id='u1', swarm_id=str(fresh.id), name='a', brief='a').save()
    await service.sweep()
    assert await SwarmRun.get(str(fresh.id)) is not None
    old = (datetime.now() - timedelta(hours=1)).strftime('%Y-%m-%d %H:%M:%S')
    assert service._older_than(old, service.ABANDONED_SECONDS)
    assert not service._older_than(datetime.now(), service.ABANDONED_SECONDS)
    # Long untouched (saving sets updated_at, so the wait is shortened instead).
    monkeypatch.setattr(service, 'ABANDONED_SECONDS', -1)
    await service.sweep()
    assert await SwarmRun.get(str(fresh.id)) is None
    assert await service.workers_of(str(fresh.id)) == []


async def test_added_work_with_no_team_left_stays_in_the_project(db, team):  # noqa: F811
    import asyncio

    from cognitrix.projects.models import Project
    from cognitrix.swarms import service
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    team.gate = asyncio.Event()
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[{'name': 'a', 'brief': 'a', 'role': 'Coder'}]))
    await service.begin_plan('u1', sid)
    await Project.update_one({'id': project.id}, {'agents': []})
    with pytest.raises(service.SwarmError) as outside:
        await service.add_workers('u1', sid, service.parse_specs([{'brief': 'b', 'role': 'Outsider'}]), added_by='a')
    assert outside.value.code == 'not_in_team'
    rows = await service.add_workers('u1', sid, service.parse_specs([{'brief': 'b', 'role': 'self'}]), added_by='a')
    assert rows[0].agent_id == BOSS.id
    team.gate.set()
    await _settle()


async def test_a_plan_card_gets_the_whole_brief_and_a_roster_only_for_a_team(db, team):  # noqa: F811
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmRun
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _team_lead(project)
    long_brief = 'step ' * 400
    sid = _swarm_id(await _call(spawn_workers, plan=True, workers=[{'name': 'a', 'brief': long_brief, 'role': 'Coder'}]))
    swarm = await service.get_swarm('u1', sid)
    public = await service.public_swarm(swarm)
    assert public['workers'][0]['brief'] == long_brief.strip() and len(public['team']) == 3
    await SwarmRun.update_one({'id': swarm.id}, {'project_id': ''})
    public = await service.public_swarm(await service.get_swarm('u1', sid))
    assert public['team'] == []


def test_project_team_is_on_by_default_only_in_a_persons_project_chat():
    from types import SimpleNamespace as S

    from cognitrix.projects.team import team_on

    assert team_on(S(project_id='p1', project_team=None))
    assert not team_on(S(project_id='p1', project_team=False))
    assert not team_on(S(project_id=None, project_team=None))
    for field in ('started_by', 'task_id', 'run_id', 'team_id', 'group_chat', 'incognito'):
        assert not team_on(S(project_id='p1', project_team=None, **{field: {'swarm_id': 's'} if field == 'started_by' else 'x'}))
    assert team_on(S(project_id='p1', project_team=True, started_by={'agent_id': 'a'}))


async def test_a_project_without_a_team_still_gets_ordinary_swarms(db, team):  # noqa: F811
    from cognitrix.tools.swarm import spawn_workers

    project = await _project(agents=(BOSS,))
    await _lead(project_id=str(project.id))  # Team left at its default
    outcome = await _call(spawn_workers, workers=[{'brief': 'x', 'role': 'Outsider'}])
    assert outcome.status == 'success', outcome.text
    await _settle()


def test_team_off_on_a_new_chat_is_kept():
    """Review: a new project chat's explicit "off" was compared as bool(None)."""
    from types import SimpleNamespace as S

    from cognitrix.projects.team import team_on
    from cognitrix.utils.sse import apply_team_choice

    fresh = S(project_id='p1', project_team=None)
    assert apply_team_choice(fresh, False) and fresh.project_team is False and not team_on(fresh)
    assert not apply_team_choice(fresh, False)
    assert apply_team_choice(fresh, True) and fresh.project_team is True
    # Not a choice, or not a project chat: nothing changes.
    untouched = S(project_id='p1', project_team=None)
    assert not apply_team_choice(untouched, None) and untouched.project_team is None
    assert not apply_team_choice(S(project_id=None, project_team=None), False)


async def test_an_explicit_team_that_lost_its_agents_says_so(db, team):  # noqa: F811
    from cognitrix.projects.models import Project
    from cognitrix.tools.swarm import spawn_workers

    project = await _project()
    await _lead(project_id=str(project.id), project_team=True)
    await Project.update_one({'id': project.id}, {'agents': [BOSS.id]})
    out = await _call(spawn_workers, workers=[{'brief': 'x'}])
    assert out.status != 'success' and 'fewer than two agents' in out.text
    # The same project chat that never chose gets an ordinary swarm.
    await _lead(project_id=str(project.id))
    assert (await _call(spawn_workers, workers=[{'brief': 'x'}])).status == 'success'
    await _settle()


async def test_a_project_default_swarm_still_asks_above_the_limit(db, team):  # noqa: F811
    from cognitrix.tools.swarm import spawn_workers, swarm_requested

    await _lead()
    token = swarm_requested.set('default')
    try:
        out = await _call(spawn_workers, items=[str(i) for i in range(6)], brief='do {item}')
    finally:
        swarm_requested.reset(token)
    assert out.status == 'error' and out.error.code == 'needs_confirmation'


def test_the_plan_roster_warns_for_each_agent(monkeypatch):
    from cognitrix.providers import harness, side
    from cognitrix.providers.base import LLM
    from cognitrix.swarms import service

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    api = LLM(provider='anthropic', model='claude-sonnet-5-5', api_key='k-1234567890')
    monkeypatch.setattr(side, 'background_llm', lambda llm: (api, ''))
    agent = _agent('a-cx', 'Cx')
    agent.llm = LLM(provider='codex', model='gpt-6.2-sol')
    assert 'so this part will use claude-sonnet-5-5 instead' in service._stand_in_note(agent)
    # On the person's own computer Codex runs for an editor, but not for a part
    # that may only look (its read-only sandbox still runs commands).
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setattr(harness, 'find_program', lambda key: '/bin/true')
    assert service._stand_in_note(agent) == ''
    assert 'can still run commands' in service._stand_in_note(agent, look_only=True)
    agent.llm = LLM(provider='claude-code', model='claude-sonnet-5-5')
    assert service._stand_in_note(agent, look_only=True) == ''
