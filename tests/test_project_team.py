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
    # Outside a team chat any agent or made-up role still works.
    await _lead(project_id=str(project.id))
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
        view = await routes.chat_team(str(lead.id), ctx)
        assert view['available'] and not view['on'] and len(view['team']) == 3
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
            assert 'is waiting for' in answer and 'which you hold' in answer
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
