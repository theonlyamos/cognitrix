"""Agent tools for task triggers: Add, List, Update and Delete Task Trigger, and Create Task's triggers."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from cognitrix.tasks.automation import PENDING, TaskTrigger, TriggerEvent, token_matches
from cognitrix.tasks.base import Task
from cognitrix.tasks.run import TaskRun
from cognitrix.tools.base import ToolManager

NAMES = ('add_task_trigger', 'list_task_triggers', 'update_task_trigger', 'delete_task_trigger')


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _patch_odbms_sqlite
    from cognitrix.tasks.run import TaskRunHead

    db_file = str(tmp_path / 'trigger_tools.db')
    if hasattr(DBMS, 'initialize_async'):
        await DBMS.initialize_async('sqlite', database=db_file)
    else:
        DBMS.initialize('sqlite', database=db_file)
    _patch_odbms_sqlite()
    for model in (Task, TaskRun, TaskRunHead, TaskTrigger, TriggerEvent):
        create = getattr(model, '_create_table_async', None) or model.create_table
        await create()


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


@pytest.mark.asyncio
async def test_webhook_from_chat_shows_the_url_once(db):
    from cognitrix.tools.triggers import add_task_trigger, list_task_triggers

    task = await _task()
    with _as('u1'):
        out = await add_task_trigger.run('webhook', task_ref='Watch prices', name='CI')
        listed = await list_task_triggers.run(task_ref=str(task.id))
    text = out.outcome.text
    assert out.outcome.status == 'success', out.outcome
    [row] = await TaskTrigger.find({'task_id': str(task.id)})
    url = next(line for line in text.splitlines() if 'Webhook URL' in line).split(': ', 1)[1]
    assert url.startswith(f'https://cog.example/api/') and f'/hooks/{row.id}/' in url
    token = url.rsplit('/', 1)[1]
    assert token_matches(row, token) and row.token_hint == token[-4:]
    assert row.requested_by == 'u1' and row.authority_kind == 'jwt' and row.authority_id == 'u1'
    assert row.owner_id == 'u1' and row.name == 'CI'
    assert token not in listed.outcome.text and f'URL ends …{token[-4:]}' in listed.outcome.text
    assert 'Schedule: ' in listed.outcome.text


@pytest.mark.asyncio
async def test_inside_a_task_run_the_task_can_be_left_out(db):
    from cognitrix.tools.triggers import add_task_trigger

    task = await _task()
    with _as('u1', task_id=str(task.id), run_id='run-1'):
        out = await add_task_trigger.run('webhook')
    assert out.outcome.status == 'success', out.outcome
    assert len(await TaskTrigger.find({'task_id': str(task.id)})) == 1
    with _as('u1'):
        missing = await add_task_trigger.run('webhook')
    assert missing.outcome.status != 'success' and 'Name the task' in missing.outcome.error.message


@pytest.mark.asyncio
async def test_page_trigger_takes_its_first_look_and_bad_selectors_fail(db, monkeypatch):
    from cognitrix.tasks import watch_triggers as watch
    from cognitrix.tools.triggers import add_task_trigger

    page = '<html><body><div class="price">Price: $10</div></body></html>'

    async def fetch(url):
        return 'text/html', page.encode()

    monkeypatch.setattr(watch, '_fetch', fetch)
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
async def test_gmail_and_calendar_need_the_connected_app(db, monkeypatch):
    from cognitrix.tools.triggers import add_task_trigger

    async def none(*_a, **_k):
        return None

    monkeypatch.setattr('cognitrix.tasks.mail_triggers.gmail_connection', none)
    monkeypatch.setattr('cognitrix.meetings.calendar_calls.calendar_connection', none)
    await _task()
    with _as('u1'):
        mail = await add_task_trigger.run('email', task_ref='Watch prices', match='invoice')
        cal = await add_task_trigger.run('calendar', task_ref='Watch prices')
    assert 'Connect Gmail' in mail.outcome.error.message
    assert 'Connect Google Calendar' in cal.outcome.error.message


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
    with _as('u1', folders=turn, device='pc-1'):
        on_pc = await add_task_trigger.run('folder', task_ref='Watch prices', target=str(inside))
    assert ok.outcome.status == 'success', ok.outcome
    assert refused.outcome.status != 'success' and 'outside the working folders' in refused.outcome.error.message
    assert on_pc.outcome.status != 'success' and "person's PC" in on_pc.outcome.error.message


@pytest.mark.asyncio
async def test_pause_resume_new_url_and_delete(db):
    from cognitrix.tools.triggers import add_task_trigger, delete_task_trigger, update_task_trigger

    task = await _task()
    with _as('u1'):
        await add_task_trigger.run('webhook', task_ref='Watch prices', name='Deploys')
        [row] = await TaskTrigger.find({'task_id': str(task.id)})
        old_hash = row.token_hash
        paused = await update_task_trigger.run('Deploys', task_ref='Watch prices', enabled=False)
        assert (await TaskTrigger.get(row.id)).enabled is False and 'paused' in paused.outcome.text
    with _as('u1', api_key_id='k1', scopes=frozenset({'write', 'run'})):
        resumed = await update_task_trigger.run(str(row.id), task_ref='Watch prices', enabled=True,
                                                new_webhook_url=True)
    stored = await TaskTrigger.get(row.id)
    assert resumed.outcome.status == 'success', resumed.outcome
    assert stored.enabled is True and stored.authority_kind == 'api_key' and stored.authority_id == 'k1'
    assert stored.token_hash != old_hash and 'Webhook URL' in resumed.outcome.text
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
async def test_a_task_without_an_agent_gets_the_calling_agent(db):
    from cognitrix.tools.triggers import add_task_trigger

    task = await _task(assigned_agents=[])
    with _as('u1'):
        out = await add_task_trigger.run('webhook', task_ref=str(task.id), parent=Me())
        bare = await add_task_trigger.run('webhook', task_ref=str(task.id))
    assert out.outcome.status == 'success', out.outcome
    assert 'you were assigned' in ' '.join(out.outcome.warnings)
    assert (await Task.get(task.id)).assigned_agents == ['agent-me']
    assert bare.outcome.status == 'success'


@pytest.mark.asyncio
async def test_create_task_adds_triggers_and_reports_the_ones_that_failed(db):
    from cognitrix.tools.management import create_task

    with _as('u1'):
        out = await create_task.run(
            'Release notes', 'Write notes when a release is published', parent=Me(),
            triggers=[{'kind': 'webhook', 'name': 'GitHub release'}, {'kind': 'telepathy'}])
        bad = await create_task.run('X', 'Y', triggers='webhook', parent=Me())
    assert out.outcome.status == 'success', out.outcome
    [task] = [t for t in await Task.all() if t.title == 'Release notes']
    assert task.assigned_agents == ['agent-me'] and task.schedule_enabled is False
    [row] = await TaskTrigger.find({'task_id': str(task.id)})
    assert row.name == 'GitHub release'
    assert 'Webhook URL' in out.outcome.text and f'/hooks/{row.id}/' in out.outcome.text
    assert any('telepathy' in w and 'not added' in w for w in out.outcome.warnings)
    assert bad.outcome.status != 'success'


@pytest.mark.asyncio
async def test_api_route_still_creates_and_pauses_through_the_same_rules(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import automations
    from cognitrix.common.security import AuthContext

    ctx = AuthContext(user=SimpleNamespace(id='u1'), api_key=None)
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


def test_every_step_and_chat_gets_the_trigger_tools():
    from cognitrix.tasks.runtime import build_runtime_snapshot
    from cognitrix.tools.triggers import add_task_trigger

    agent = SimpleNamespace(
        id='a1', name='A', system_prompt='p', tools=[add_task_trigger],
        llm=SimpleNamespace(provider='openai', model='m', base_url=None, temperature=0.1,
                            max_tokens=100, context_window=1000, supports_tool_use=True,
                            is_multimodal=False, extra_body={}, response_format=None),
    )
    assert build_runtime_snapshot(agent, []).tool_names == ('Add Task Trigger',)


def test_agents_that_manage_tasks_get_the_trigger_tools():
    from pydantic import BaseModel

    from cognitrix.tools.triggers import with_trigger_tools

    class Agent(BaseModel):
        model_config = {'arbitrary_types_allowed': True}
        tools: list = []

    create = ToolManager.get_by_name('create_task')
    search = ToolManager.get_by_name('search')
    manager = with_trigger_tools(Agent(tools=[create]))
    names = {t.name for t in manager.tools}
    assert {'Add Task Trigger', 'List Task Triggers', 'Update Task Trigger', 'Delete Task Trigger'} <= names
    assert with_trigger_tools(manager) is manager, 'nothing added twice'
    plain = Agent(tools=[search] if search else [])
    assert with_trigger_tools(plain) is plain
