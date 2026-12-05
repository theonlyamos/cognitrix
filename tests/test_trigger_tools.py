"""Agent tools for task triggers: Add, List, Update and Delete Task Trigger, and Create Task's triggers."""
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest

from cognitrix.tasks.automation import PENDING, AgentNotification, TaskTrigger, TriggerEvent, token_matches
from cognitrix.tasks.base import Task
from cognitrix.tasks.run import TaskRun
from cognitrix.tools.base import ToolManager

NAMES = ('add_task_trigger', 'list_task_triggers', 'update_task_trigger', 'delete_task_trigger')


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.models.api_key import APIKey
    from cognitrix.models.credential import Credential
    from cognitrix.models.user import User
    from cognitrix.tasks.pr_watch import PullRequestWatch
    from cognitrix.tasks.run import TaskRunHead

    db_file = str(tmp_path / 'trigger_tools.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    for model in (Task, TaskRun, TaskRunHead, TaskTrigger, TriggerEvent, AgentNotification, APIKey,
                  PullRequestWatch, User, Credential):
        create = model.create_table_async
        await create()
    real_get = User.get

    async def get_user(user_id, *a, **k):
        if user_id in ('u1', 'intruder'):
            return SimpleNamespace(id=user_id, role=None, email=f'{user_id}@example.com')
        return await real_get(user_id, *a, **k)

    monkeypatch.setattr(User, 'get', get_user)


@pytest.fixture(autouse=True)
def public_address(monkeypatch):
    from cognitrix.common import addresses

    monkeypatch.setattr(addresses, 'hooks_url', lambda: 'https://cog.example')


@contextmanager
def _as(user_id='u1', **kw):
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    token = set_execution_context(ToolExecutionContext(user_id=user_id, **kw))
    try:
        yield
    finally:
        reset_execution_context(token)


async def _task(title='Watch prices', **kw):
    kw.setdefault('owner_id', 'u1')
    kw.setdefault('assigned_agents', ['a1'])
    task = Task(title=title, description='watch the thing', **kw)
    await task.save()
    return task


class Me:
    id = 'agent-me'
    name = 'Assistant'
    mcp_servers: list = []
    owner_id = 'u1'


def _ctx(user='u1'):
    from cognitrix.common.security import AuthContext

    return AuthContext(user=SimpleNamespace(id=user), api_key=None)


def _serve_page(monkeypatch, pages):
    from cognitrix.tasks import watch_triggers as watch

    async def fetch(url):
        return 'text/html', pages[url].encode()

    monkeypatch.setattr(watch, '_fetch', fetch)


def test_tools_are_registered_and_only_removing_asks():
    from cognitrix.safety.permissions import READ_ONLY_TOOLS, default_behavior

    for name in NAMES:
        tool = ToolManager.get_by_name(name)
        assert tool is not None and tool.category == 'triggers', name
    assert default_behavior(ToolManager.get_by_name('add_task_trigger')) == 'runs'
    assert default_behavior(ToolManager.get_by_name('update_task_trigger')) == 'runs'
    assert default_behavior(ToolManager.get_by_name('delete_task_trigger')) == 'asks'
    assert 'list_task_triggers' in READ_ONLY_TOOLS and 'add_task_trigger' not in READ_ONLY_TOOLS
    params = ToolManager.get_by_name('add_task_trigger').to_dict_format()['function']['parameters']
    assert 'parent' not in params['properties'] and params['required'] == ['kind']


def test_create_task_schema_describes_each_trigger():
    params = ToolManager.get_by_name('create_task').to_dict_format()['function']['parameters']
    items = params['properties']['triggers']['items']
    assert items['required'] == ['kind'] and 'calendar' in items['properties']['kind']['enum']
    assert {'target', 'match', 'every_minutes', 'lead_minutes', 'name'} <= set(items['properties'])


# --- webhooks: the URL never lands in tool output ------------------------------------

@pytest.mark.asyncio
async def test_agent_webhook_url_waits_for_the_owner_and_shows_once(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import automations
    from cognitrix.tools.triggers import add_task_trigger, list_task_triggers

    task = await _task()
    with _as('u1'):
        out = await add_task_trigger.run('webhook', task_ref='Watch prices', name='CI', parent=Me())
        listed = await list_task_triggers.run(task_ref=str(task.id))
    assert out.outcome.status == 'success', out.outcome
    [row] = await TaskTrigger.find({'task_id': str(task.id)})
    assert '/hooks/' not in out.outcome.text and row.pending_secret and row.token_hint in out.outcome.text
    assert row.created_by_agent == 'agent-me' and row.authority_kind == 'jwt' and row.authority_id == 'u1'
    assert 'waiting for the person to copy' in listed.outcome.text
    [alert] = await AgentNotification.find({'user_id': 'u1'})
    assert alert.link == f'/tasks/{task.id}' and '/hooks/' not in alert.message

    shown = await automations.reveal_trigger_url(task.id, row.id, _ctx())
    assert token_matches(await TaskTrigger.get(row.id), shown['token'])
    assert shown['path'].endswith(f"/hooks/{row.id}/{shown['token']}")
    assert (await TaskTrigger.get(row.id)).pending_secret is None
    with pytest.raises(HTTPException) as again:
        await automations.reveal_trigger_url(task.id, row.id, _ctx())
    assert again.value.status_code == 422
    with pytest.raises(HTTPException) as other:
        await automations.reveal_trigger_url(task.id, row.id, _ctx('intruder'))
    assert other.value.status_code == 404


def _url_in(text):
    return next((word for line in text.splitlines() for word in line.split() if '/hooks/' in word), None)


class Other(Me):
    id = 'agent-other'


@pytest.mark.asyncio
async def test_an_agent_sees_the_webhook_url_of_a_task_it_made(db):
    from cognitrix.tools.triggers import add_task_trigger, update_task_trigger

    task = await _task(created_by={'agent_id': 'agent-me', 'user_id': 'u1'})
    with _as('u1'):
        mine = await add_task_trigger.run('webhook', task_ref='Watch prices', name='CI', parent=Me())
        theirs = await add_task_trigger.run('webhook', task_ref='Watch prices', name='Other', parent=Other())
    assert mine.outcome.status == 'success' and theirs.outcome.status == 'success'
    row = next(r for r in await TaskTrigger.find({'task_id': str(task.id)}) if r.name == 'CI')
    url = _url_in(mine.outcome.text)
    assert url and url.startswith('https://cog.example/') and token_matches(row, url.rsplit('/', 1)[-1])
    assert _url_in(theirs.outcome.text) is None, 'an agent that did not make the task never sees it'
    with _as('u1'):
        new = await update_task_trigger.run('CI', task_ref='Watch prices', new_webhook_url=True, parent=Me())
        other_new = await update_task_trigger.run('Other', task_ref='Watch prices', new_webhook_url=True,
                                                  parent=Me())
    new_url = _url_in(new.outcome.text)
    assert new_url and new_url != url and token_matches(await TaskTrigger.get(row.id), new_url.rsplit('/', 1)[-1])
    assert _url_in(other_new.outcome.text), 'its own task, whoever made the trigger'


@pytest.mark.asyncio
async def test_send_to_hosts_saves_the_url_as_a_sign_in_for_exact_hosts(db, monkeypatch):
    from cognitrix import agents
    from cognitrix.credentials import find_row, open_secret
    from cognitrix.tools.triggers import add_task_trigger, delete_task_trigger, update_task_trigger

    saved: dict = {}

    async def get_agent(agent_id, *a, **k):
        return SimpleNamespace(id=agent_id, credentials=['GITHUB_TOKEN'])

    async def update_agent(query, changes, *a, **k):
        saved.update(changes)

    monkeypatch.setattr(agents.Agent, 'get', get_agent)
    monkeypatch.setattr(agents.Agent, 'update_one', update_agent)

    class Limited(Me):
        credentials = ['GITHUB_TOKEN']

    task = await _task()
    with _as('u1'):
        star = await add_task_trigger.run('webhook', task_ref='Watch prices', send_to_hosts=['*.github.com'],
                                          parent=Limited())
        out = await add_task_trigger.run('webhook', task_ref='Watch prices', name='Pushes',
                                         send_to_hosts=['https://api.github.com/'], parent=Limited())
    assert star.outcome.status != 'success' and 'exact host' in star.outcome.error.message
    assert out.outcome.status == 'success', out.outcome
    [row] = await TaskTrigger.find({'task_id': str(task.id)})
    assert row.credential_name == 'WEBHOOK_PUSHES' and _url_in(out.outcome.text) is None
    assert '{{secret:WEBHOOK_PUSHES}}' in out.outcome.text
    cred = await find_row('u1', 'WEBHOOK_PUSHES')
    assert cred.allowed_hosts == ['api.github.com'] and cred.kind == 'token'
    first = open_secret(cred)['value']
    assert token_matches(row, first.rsplit('/', 1)[-1])
    assert saved['credentials'] == ['GITHUB_TOKEN', 'WEBHOOK_PUSHES'], 'the agent may use the sign-in it made'

    with _as('u1'):
        await update_task_trigger.run('Pushes', task_ref='Watch prices', new_webhook_url=True, parent=Limited())
    second = open_secret(await find_row('u1', 'WEBHOOK_PUSHES'))['value']
    assert second != first and token_matches(await TaskTrigger.get(row.id), second.rsplit('/', 1)[-1])
    with _as('u1'):
        await delete_task_trigger.run('Pushes', task_ref='Watch prices')
    assert await find_row('u1', 'WEBHOOK_PUSHES') is None


@pytest.mark.asyncio
async def test_inside_a_task_run_the_task_can_be_left_out(db):
    from cognitrix.tools.triggers import add_task_trigger

    task = await _task()
    with _as('u1', task_id=str(task.id), run_id='run-1'):
        out = await add_task_trigger.run('webhook', parent=Me())
    assert out.outcome.status == 'success', out.outcome
    assert len(await TaskTrigger.find({'task_id': str(task.id)})) == 1
    with _as('u1'):
        missing = await add_task_trigger.run('webhook')
    assert missing.outcome.status != 'success' and 'Name the task' in missing.outcome.error.message


# --- watches --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_page_trigger_takes_its_first_look_and_bad_selectors_fail(db, monkeypatch):
    from cognitrix.tools.triggers import add_task_trigger

    _serve_page(monkeypatch, {'https://shop.test/x': '<html><body><div class="price">Price: $10</div></body></html>'})
    task = await _task()
    with _as('u1'):
        out = await add_task_trigger.run('page', task_ref='Watch prices', target='https://shop.test/x',
                                         match='.price', every_minutes=10)
        bad = await add_task_trigger.run('page', task_ref='Watch prices', target='https://shop.test/x',
                                         match='#nothing')
        unknown = await add_task_trigger.run('carrier pigeon', task_ref='Watch prices')
    assert out.outcome.status == 'success', out.outcome
    assert 'watches https://shop.test/x' in out.outcome.text and 'looks every 10 min' in out.outcome.text
    [row] = await TaskTrigger.find({'task_id': str(task.id)})
    assert row.kind == 'page' and row.cursor, 'the first look recorded the page'
    assert bad.outcome.status != 'success' and 'Nothing on the page matches' in bad.outcome.error.message
    assert unknown.outcome.status != 'success' and 'Unknown kind' in unknown.outcome.error.message
    assert len(await TaskTrigger.find({'task_id': str(task.id)})) == 1


@pytest.mark.asyncio
async def test_turning_on_a_trigger_that_is_on_keeps_what_it_saw(db, monkeypatch):
    from cognitrix.tasks import watch_triggers as watch
    from cognitrix.tools.triggers import add_task_trigger, update_task_trigger

    pages = {'https://shop.test/x': '<p>Price: 10</p>'}
    _serve_page(monkeypatch, pages)
    task = await _task()
    with _as('u1'):
        await add_task_trigger.run('page', task_ref='Watch prices', target='https://shop.test/x', name='Price')
        [row] = await TaskTrigger.find({'task_id': str(task.id)})
        pages['https://shop.test/x'] = '<p>Price: 12</p>'
        again = await update_task_trigger.run('Price', task_ref='Watch prices', enabled=True)
    assert again.outcome.status == 'success', again.outcome
    stored = await TaskTrigger.get(row.id)
    assert stored.cursor == row.cursor, 'the baseline stays'
    assert await watch.check_now(stored, datetime(2030, 6, 1)), 'the change from 10 to 12 is still reported'


@pytest.mark.asyncio
async def test_a_failed_call_changes_nothing(db, monkeypatch):
    from cognitrix.tools.triggers import add_task_trigger, update_task_trigger

    async def gmail(*_a, **_k):
        return SimpleNamespace(id='g1', status='connected', account='me@example.com')

    async def no_servers(_agent, **_k):
        return []

    monkeypatch.setattr('cognitrix.tasks.mail_triggers.mail_connection', gmail)
    monkeypatch.setattr('cognitrix.mcp.registry.agent_servers', no_servers)
    _serve_page(monkeypatch, {'https://feed.test/x': '<rss><channel></channel></rss>'})
    bare = await _task('Bare', assigned_agents=[])
    feed_task = await _task()
    with _as('u1'):
        mail = await add_task_trigger.run('gmail', task_ref='Bare', parent=Me())
        await add_task_trigger.run('feed', task_ref='Watch prices', target='https://feed.test/x', name='News')
        both = await update_task_trigger.run('News', task_ref='Watch prices', enabled=False, new_webhook_url=True)
    assert mail.outcome.status != 'success' and 'may not use Gmail' in mail.outcome.error.message
    assert (await Task.get(bare.id)).assigned_agents == [], 'the failed call assigned nobody'
    assert both.outcome.status != 'success' and 'Only webhook triggers' in both.outcome.error.message
    [feed] = await TaskTrigger.find({'task_id': str(feed_task.id)})
    assert feed.enabled is True, 'the failed call did not pause it'


@pytest.mark.asyncio
async def test_gmail_and_calendar_need_the_connected_app_and_the_agents_grant(db, monkeypatch):
    from cognitrix.tools.triggers import add_task_trigger

    async def none(*_a, **_k):
        return None

    monkeypatch.setattr('cognitrix.tasks.mail_triggers.mail_connection', none)
    monkeypatch.setattr('cognitrix.meetings.calendar_calls.calendar_connection', none)
    await _task()
    with _as('u1'):
        mail = await add_task_trigger.run('email', task_ref='Watch prices', match='invoice', parent=Me())
        cal = await add_task_trigger.run('calendar', task_ref='Watch prices', parent=Me())
    assert 'Connect Gmail' in mail.outcome.error.message
    assert 'Connect Google Calendar' in cal.outcome.error.message

    async def gmail(*_a, **_k):
        return SimpleNamespace(id='g1', status='connected', account='me@example.com')

    granted = {'agent-me'}

    async def servers(agent, **_k):
        return [SimpleNamespace(id='g1')] if str(agent.id) in granted else []

    async def get_agent(agent_id):
        return Me() if agent_id == 'agent-me' else SimpleNamespace(id=agent_id, name='Other', mcp_servers=[])

    monkeypatch.setattr('cognitrix.tasks.mail_triggers.mail_connection', gmail)
    monkeypatch.setattr('cognitrix.mcp.registry.agent_servers', servers)
    monkeypatch.setattr('cognitrix.agents.Agent.get', get_agent)
    mine = await _task('Mine', assigned_agents=['agent-me'])
    with _as('u1'):
        ok = await add_task_trigger.run('gmail', task_ref='Mine', match='invoice', parent=Me())
        theirs = await add_task_trigger.run('gmail', task_ref='Watch prices', parent=Me())
    assert ok.outcome.status == 'success', ok.outcome
    assert theirs.outcome.status != 'success', 'the agent running that task (a1) has no Gmail'
    [row] = await TaskTrigger.find({'task_id': str(mine.id)})

    from cognitrix.tasks.trigger_service import still_allowed

    ok = await still_allowed(row)
    assert ok, (await TaskTrigger.get(row.id)).error
    granted.clear()
    assert not await still_allowed(row)
    stored = await TaskTrigger.get(row.id)
    assert stored.enabled is False and 'may not use Gmail' in stored.error


@pytest.mark.asyncio
async def test_folder_trigger_only_watches_this_turns_folders(db, tmp_path, monkeypatch):
    from cognitrix.common import folders
    from cognitrix.tools.triggers import add_task_trigger

    inside = tmp_path / 'inbox'
    inside.mkdir()
    outside = tmp_path / 'elsewhere'
    outside.mkdir()
    monkeypatch.setattr(folders, 'validate_folder', lambda path: SimpleNamespace(path=str(path)))
    turn = (folders.Folder(path=str(inside), access=folders.WRITE, name='inbox', primary=True),)
    await _task()
    with _as('u1', folders=turn):
        ok = await add_task_trigger.run('folder', task_ref='Watch prices', target=str(inside), match='*.pdf')
        refused = await add_task_trigger.run('folder', task_ref='Watch prices', target=str(outside))
        no_target = await add_task_trigger.run('folder', task_ref='Watch prices')
    with _as('u1', folders=turn, device='pc-1'):
        on_pc = await add_task_trigger.run('folder', task_ref='Watch prices', target=str(inside))
    with _as('u1', folders=turn, sandbox=True):
        in_sandbox = await add_task_trigger.run('folder', task_ref='Watch prices', target=str(inside))
    assert ok.outcome.status == 'success', ok.outcome
    assert refused.outcome.status != 'success' and 'outside the working folders' in refused.outcome.error.message
    assert 'which folder' in no_target.outcome.error.message
    assert on_pc.outcome.status != 'success' and "person's PC" in on_pc.outcome.error.message
    assert in_sandbox.outcome.status != 'success' and 'sandbox' in in_sandbox.outcome.error.message


def test_calendar_looks_at_least_once_per_lead_time():
    from cognitrix.tasks.trigger_service import _minutes

    assert _minutes('calendar', 30, 5) == 5
    assert _minutes('calendar', 2, 10) == 2
    assert _minutes('page', 60, 5) == 60


# --- pause, resume, new URL, delete ------------------------------------------------------

@pytest.mark.asyncio
async def test_pause_resume_new_url_and_delete(db):
    from cognitrix.tools.triggers import add_task_trigger, delete_task_trigger, update_task_trigger

    task = await _task()
    with _as('u1'):
        await add_task_trigger.run('webhook', task_ref='Watch prices', name='Deploys', parent=Me())
        [row] = await TaskTrigger.find({'task_id': str(task.id)})
        old_hash = row.token_hash
        paused = await update_task_trigger.run('Deploys', task_ref='Watch prices', enabled=False)
        assert (await TaskTrigger.get(row.id)).enabled is False and 'paused' in paused.outcome.text
    with _as('u1', api_key_id='k1', scopes=frozenset({'write'})):
        no_run = await update_task_trigger.run(str(row.id), task_ref='Watch prices', new_webhook_url=True)
    assert no_run.outcome.error.code == 'authorization_denied'
    assert (await TaskTrigger.get(row.id)).token_hash == old_hash
    with _as('u1', api_key_id='k1', scopes=frozenset({'write', 'run'})):
        resumed = await update_task_trigger.run(str(row.id), task_ref='Watch prices', enabled=True,
                                                new_webhook_url=True)
    stored = await TaskTrigger.get(row.id)
    assert resumed.outcome.status == 'success', resumed.outcome
    assert stored.enabled is True and stored.authority_kind == 'api_key' and stored.authority_id == 'k1'
    assert stored.token_hash != old_hash and '/hooks/' not in resumed.outcome.text and stored.pending_secret
    with _as('u1'):
        nothing = await update_task_trigger.run('Deploys', task_ref='Watch prices')
        event = TriggerEvent(trigger_id=str(row.id), task_id=str(task.id), status=PENDING)
        await event.save()
        gone = await delete_task_trigger.run('Deploys', task_ref='Watch prices')
        again = await delete_task_trigger.run('Deploys', task_ref='Watch prices')
    assert nothing.outcome.error.code == 'nothing_to_update'
    assert gone.outcome.status == 'success' and await TaskTrigger.get(row.id) is None
    assert (await TriggerEvent.get(event.id)).status == 'dropped'
    assert again.outcome.status != 'success' and 'was not found' in again.outcome.error.message


@pytest.mark.asyncio
async def test_a_person_rotating_in_the_app_becomes_the_authority(db):
    from cognitrix.api.routes import automations

    task = await _task()
    trigger = TaskTrigger(task_id=str(task.id), owner_id='u1', token_hash='x', authority_kind='api_key',
                          authority_id='k-old', requested_by='u1')
    await trigger.save()
    out = await automations.rotate_trigger(task.id, trigger.id, _ctx())
    stored = await TaskTrigger.get(trigger.id)
    assert out['token'] and stored.authority_kind == 'jwt' and stored.authority_id == 'u1'


@pytest.mark.asyncio
async def test_a_stopped_pull_request_watch_shows_and_cannot_be_resumed(db):
    from cognitrix.tools.triggers import list_task_triggers, update_task_trigger

    task = await _task()
    trigger = TaskTrigger(task_id=str(task.id), owner_id='u1', kind='github', name='PR', token_hash='x',
                          source_id='gone', enabled=False)
    await trigger.save()
    with _as('u1'):
        listed = await list_task_triggers.run(task_ref=str(task.id))
        resume = await update_task_trigger.run('PR', task_ref=str(task.id), enabled=True)
    assert 'stopped' in listed.outcome.text and 'Watch Pull Request' in listed.outcome.text
    assert resume.outcome.status != 'success' and 'Watch Pull Request' in resume.outcome.error.message


# --- who may -------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_other_people_and_unsigned_runs_cannot_add_triggers(db):
    from cognitrix.tools.triggers import add_task_trigger, list_task_triggers

    task = await _task()
    with _as('intruder'):
        theirs = await add_task_trigger.run('webhook', task_ref=str(task.id))
        look = await list_task_triggers.run(task_ref=str(task.id))
    with _as(None, task_id=str(task.id), run_id='run-1', scopes=frozenset()):
        unsigned = await add_task_trigger.run('webhook')
    with _as('u1', api_key_id='k1', scopes=frozenset({'write'})):
        no_run_scope = await add_task_trigger.run('webhook', task_ref=str(task.id))
    assert theirs.outcome.status != 'success' and 'was not found' in theirs.outcome.error.message
    assert look.outcome.status != 'success'
    assert unsigned.outcome.status != 'success' and unsigned.outcome.error.code == 'authorization_denied'
    assert no_run_scope.outcome.error.code == 'authorization_denied'
    assert await TaskTrigger.find({'task_id': str(task.id)}) == []


@pytest.mark.asyncio
async def test_pollers_pause_a_watch_whose_key_is_gone(db, monkeypatch):
    from cognitrix.tasks import watch_triggers as watch

    looked = []

    async def fetch(url):
        looked.append(url)
        return 'text/html', b'<p>x</p>'

    monkeypatch.setattr(watch, '_fetch', fetch)
    task = await _task()
    trigger = TaskTrigger(task_id=str(task.id), owner_id='u1', kind='page', token_hash='x',
                          source_id='https://shop.test/x', authority_kind='api_key', authority_id='revoked-key',
                          requested_by='u1')
    await trigger.save()
    await watch.poll_watch_triggers(datetime(2030, 6, 1))
    stored = await TaskTrigger.get(trigger.id)
    assert looked == [] and stored.enabled is False and 'API key' in stored.error


# --- assigning the runner ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_task_without_an_agent_gets_the_calling_agent_unless_someone_was_first(db):
    from cognitrix.tasks.trigger_service import _assign_runner
    from cognitrix.tools.triggers import add_task_trigger

    task = await _task(assigned_agents=[])
    with _as('u1'):
        out = await add_task_trigger.run('webhook', task_ref=str(task.id), parent=Me())
        bare = await add_task_trigger.run('webhook', task_ref=str(task.id))
    assert out.outcome.status == 'success', out.outcome
    assert 'you were assigned' in ' '.join(out.outcome.warnings)
    assert (await Task.get(task.id)).assigned_agents == ['agent-me']
    assert bare.outcome.status == 'success'

    other = await _task('Raced', assigned_agents=[])
    stale = await Task.get(other.id)
    await Task.update_one({'id': other.id}, {'assigned_agents': ['first']})
    note = await _assign_runner(stale, 'second')
    assert (await Task.get(other.id)).assigned_agents == ['first'] and 'first' in note


@pytest.mark.asyncio
async def test_create_task_adds_triggers_and_needs_a_kind_for_each(db):
    from cognitrix.tools.management import create_task

    with _as('u1'):
        out = await create_task.run(
            'Release notes', 'Write notes when a release is published', parent=Me(),
            triggers=[{'kind': 'webhook', 'name': 'GitHub release'}, {'kind': 'telepathy'}])
        no_kind = await create_task.run('Feed', 'Y', parent=Me(),
                                        triggers=[{'name': 'News', 'target': 'https://feed.test/rss'}])
        bad = await create_task.run('X', 'Y', triggers='webhook', parent=Me())
    assert out.outcome.status == 'success', out.outcome
    [task] = [t for t in await Task.all() if t.title == 'Release notes']
    assert task.assigned_agents == ['agent-me'] and task.schedule_enabled is False
    [row] = await TaskTrigger.find({'task_id': str(task.id)})
    # The agent is making this task, so it sees the URL (to register it itself).
    url = next(line for line in out.outcome.text.splitlines() if '/hooks/' in line).split()[-1]
    assert row.name == 'GitHub release' and url.endswith(f'/hooks/{row.id}/' + url.rsplit('/', 1)[-1])
    assert token_matches(row, url.rsplit('/', 1)[-1])
    assert any('telepathy' in w and 'not added' in w for w in out.outcome.warnings)
    assert no_kind.outcome.status != 'success' and 'kind' in no_kind.outcome.error.message
    assert not [t for t in await Task.all() if t.title == 'Feed']
    assert bad.outcome.status != 'success'


@pytest.mark.asyncio
async def test_api_route_still_creates_and_pauses_through_the_same_rules(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import automations

    ctx = _ctx()
    task = await _task()
    created = await automations.create_trigger(task.id, automations.TriggerCreate(name='CI'), ctx)
    assert created['token'] and created['path'].endswith(created['token'])
    paused = await automations.update_trigger(task.id, created['id'], automations.TriggerPatch(enabled=False), ctx)
    assert paused['enabled'] is False
    with pytest.raises(HTTPException) as exc:
        await automations.create_trigger(task.id, automations.TriggerCreate(kind='nope'), ctx)
    assert exc.value.status_code == 422
    empty = await _task('No agent', assigned_agents=[])
    with pytest.raises(HTTPException) as exc:
        await automations.create_trigger(empty.id, automations.TriggerCreate(), ctx)
    assert exc.value.status_code == 422 and 'Assign an agent' in exc.value.detail


# --- who gets the tools ---------------------------------------------------------------------

def test_every_step_keeps_the_trigger_tools():
    from cognitrix.tasks.runtime import build_runtime_snapshot
    from cognitrix.tools.triggers import add_task_trigger

    agent = SimpleNamespace(
        id='a1', name='A', system_prompt='p', tools=[add_task_trigger],
        llm=SimpleNamespace(provider='openai', model='m', base_url=None, temperature=0.1,
                            max_tokens=100, context_window=1000, supports_tool_use=True,
                            is_multimodal=False, extra_body={}, response_format=None),
    )
    assert build_runtime_snapshot(agent, []).tool_names == ('Add Task Trigger',)


def test_every_task_run_gets_the_trigger_tools_except_ones_set_to_never():
    from cognitrix.tasks.orchestrator import _add_trigger_tools

    agent = SimpleNamespace(tools=[], tool_permissions={'Delete Task Trigger': 'deny'},
                            permission_level='auto', llm=SimpleNamespace(supports_tool_use=True))
    _add_trigger_tools([agent])
    names = {t.name for t in agent.tools}
    assert 'Add Task Trigger' in names and 'Delete Task Trigger' not in names


def test_agents_that_manage_tasks_get_the_trigger_tools():
    from pydantic import BaseModel

    from cognitrix.tools.triggers import with_trigger_tools

    class Agent(BaseModel):
        model_config = {'arbitrary_types_allowed': True}
        tools: list = []
        tool_permissions: dict = {}
        permission_level: str = 'auto'

    create = ToolManager.get_by_name('create_task')
    search = ToolManager.get_by_name('search')
    manager = with_trigger_tools(Agent(tools=[create]))
    names = {t.name for t in manager.tools}
    assert {'Add Task Trigger', 'List Task Triggers', 'Update Task Trigger', 'Delete Task Trigger'} <= names
    assert with_trigger_tools(manager) is manager, 'nothing added twice'
    plain = Agent(tools=[search] if search else [])
    assert with_trigger_tools(plain) is plain
    restricted = with_trigger_tools(Agent(tools=[create], tool_permissions={'Add Task Trigger': 'deny'}))
    assert 'Add Task Trigger' not in {t.name for t in restricted.tools}


@pytest.mark.asyncio
async def test_source_bound_trigger_does_not_check_or_disable_on_a_peer(db, monkeypatch):
    from cognitrix.devices import homes
    from cognitrix.tasks import mail_triggers, watch_triggers

    task = await _task()
    for kind in ('gmail', 'folder', 'calendar'):
        await TaskTrigger(task_id=str(task.id), owner_id='u1', kind=kind, token_hash='unused',
                          source_device='origin', authority_kind='jwt', authority_id='u1',
                          requested_by='u1').save()
    monkeypatch.setattr(homes, 'is_source_device', lambda device: device == 'peer')

    assert await mail_triggers.poll_mail_triggers(datetime(2030, 6, 1)) == 0
    assert await watch_triggers.poll_watch_triggers(datetime(2030, 6, 1)) == 0
    for trigger in await TaskTrigger.find({'task_id': str(task.id)}):
        assert trigger.enabled and trigger.checked_at is None and trigger.error is None


@pytest.mark.asyncio
async def test_foreign_key_leaves_trigger_enabled_and_unclaimed(db):
    from cognitrix.tasks import watch_triggers

    task = await _task()
    trigger = TaskTrigger(task_id=str(task.id), owner_id='u1', kind='feed', token_hash='unused',
                          authority_kind='api_key', authority_id='@device:origin:key', requested_by='u1')
    await trigger.save()
    await watch_triggers.poll_watch_triggers(datetime(2030, 6, 1))
    stored = await TaskTrigger.get(trigger.id)
    assert stored.enabled and stored.checked_at is None and stored.error is None


@pytest.mark.asyncio
async def test_webhook_management_preserves_a_reused_vault_name(db):
    from cognitrix.credentials import find_row, open_secret, seal_secret
    from cognitrix.models.credential import Credential
    from cognitrix.tasks import trigger_service

    task = await _task()
    trigger = TaskTrigger(task_id=str(task.id), owner_id='u1', token_hash='hash',
                          name='Deploy', credential_name='WEBHOOK_DEPLOY')
    await trigger.save()
    values = {'value': 'https://example.test/api/v1/hooks/a-different-trigger/token'}
    cred = Credential(owner_id='u1', kind='token', name='WEBHOOK_DEPLOY', secret=seal_secret(values),
                      allowed_hosts=['example.test'])
    await cred.save()

    assert not await trigger_service.saved_url_hosts(trigger)
    new_name = await trigger_service.share_url(trigger, 'new-token', ['deploy.example'], 'u1')
    assert new_name == 'WEBHOOK_DEPLOY_2'
    assert open_secret(await find_row('u1', cred.name)) == values
    # The old, stale binding could also be left on an older copy of the trigger.
    trigger.credential_name = cred.name
    await trigger_service.delete(trigger)
    assert open_secret(await find_row('u1', cred.name)) == values


@pytest.mark.asyncio
@pytest.mark.parametrize('initialized', [False, True])
async def test_join_waits_only_for_group_owners_triggers(db, monkeypatch, initialized):
    from unittest.mock import AsyncMock

    from cognitrix.devices import service
    from cognitrix.tasks import mail_triggers, watch_triggers

    waiting = SimpleNamespace(engine=SimpleNamespace(owner='group-owner') if initialized else None,
                              scheduling_ready=lambda: False, group_removed=False,
                              home=SimpleNamespace(group=lambda: {'owner': 'group-owner', 'fresh_pending': True}))
    monkeypatch.setattr(service, '_service', waiting)
    mail = AsyncMock(return_value=False)
    page = AsyncMock(return_value=False)
    monkeypatch.setattr(mail_triggers, '_check', mail)
    monkeypatch.setattr(watch_triggers, 'check_now', page)
    local_task = await _task(owner_id='local-user')
    for kind in ('gmail', 'page'):
        # The group task may arrive after its trigger during catch-up.
        await TaskTrigger(task_id='still-syncing', owner_id='group-owner', kind=kind, token_hash='x').save()
        await TaskTrigger(task_id=str(local_task.id), owner_id='local-user', kind=kind, token_hash='x',
                          checked_at='0000-legacy-time').save()

    now = datetime(2030, 6, 1)
    await mail_triggers.poll_mail_triggers(now)
    await watch_triggers.poll_watch_triggers(now)
    mail.assert_awaited_once()
    page.assert_awaited_once()
    for trigger in await TaskTrigger.find({'owner_id': 'group-owner'}):
        assert trigger.enabled and trigger.checked_at is None
    for trigger in await TaskTrigger.find({'owner_id': 'local-user'}):
        assert trigger.checked_at == '2030-06-01 00:00:00'
