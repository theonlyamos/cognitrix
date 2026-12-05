"""How Cognitrix stores rows on odbms 0.6: text ids made here, snake_case
table names, lists and dicts as JSON, and a database from an earlier version
set aside instead of read."""
import re
import sqlite3

import pytest


async def _sqlite(path):
    from odbms import DBMS

    await DBMS.initialize_async('sqlite', database=str(path))
    return DBMS


def _models():
    import importlib
    import pkgutil

    from odbms import Model

    import cognitrix

    for module in pkgutil.walk_packages(cognitrix.__path__, 'cognitrix.'):
        try:
            importlib.import_module(module.name)
        except Exception:
            continue
    found, stack = [], list(Model.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        if cls.__module__.startswith('cognitrix.') and cls.__module__ != 'cognitrix.db.model':
            found.append(cls)
    return found


def test_table_names_are_snake_case_and_unique():
    names: dict[str, str] = {}
    for cls in _models():
        if cls.__name__.startswith('_'):
            continue  # a private class is never stored
        table = cls.table_name()
        assert re.fullmatch(r'[a-z][a-z0-9]*(_[a-z0-9]+)*', table), (cls.__name__, table)
        assert names.setdefault(table, cls.__qualname__) == cls.__qualname__, table
    # Names odbms would guess wrong (acronyms, settings rows) are set by hand.
    by_class = {qualname.rsplit('.', 1)[-1]: table for table, qualname in names.items()}
    assert by_class['TaskRun'] == 'task_runs'
    assert by_class['TaskRunPhaseMetric'] == 'task_run_phase_metrics'
    assert by_class['APIKey'] == 'api_keys'
    assert by_class['MCPServer'] == 'mcp_servers'
    assert by_class['LLM'] == 'llms'
    assert by_class['MemorySettings'] == 'memory_settings'
    assert by_class['ArtifactData'] == 'artifact_data'
    assert by_class['GitHubRepoHook'] == 'github_repo_hooks'


def test_every_model_keeps_text_ids():
    models = _models()
    assert len(models) > 100
    for cls in models:
        assert cls.__id_type__ is str, cls.__name__


@pytest.mark.parametrize(
    ('model_name', 'factory'),
    [
        ('LLM', lambda: __import__('cognitrix.providers.base', fromlist=['LLM']).LLM(id='provided-id')),
        ('Skill', lambda: __import__('cognitrix.skills.models', fromlist=['Skill']).Skill(id='provided-id')),
        (
            'Tool',
            lambda: __import__('cognitrix.models.tool', fromlist=['Tool']).Tool(
                id='provided-id', name='test', description='test tool'
            ),
        ),
    ],
)
def test_given_ids_are_kept(model_name, factory):
    assert factory().id == 'provided-id', f'{model_name} id was replaced'


async def test_session_roundtrip_and_update(tmp_path):
    await _sqlite(tmp_path / 't.db')

    from cognitrix.sessions.base import Session

    await Session.create_table_async()

    session = Session(agent_id='agent-1', user_id='user-1')
    session.chat = [
        {'role': 'User', 'type': 'text', 'content': 'hi'},
        {'role': 'assistant', 'type': 'tool_calls', 'content': '',
         'tool_calls': [{'name': 'Read', 'arguments': {'x': 1}, 'tool_call_id': 'id1'}]},
    ]
    await session.save()
    assert isinstance(session.id, str) and len(session.id) >= 32

    session.chat.append({'role': 'assistant', 'type': 'text', 'content': 'done'})
    await session.save()

    loaded = await Session.find_one({'agent_id': 'agent-1'})
    assert loaded is not None
    assert loaded.id == session.id
    assert loaded.user_id == 'user-1'
    assert len(loaded.chat) == 3
    assert loaded.chat[1]['tool_calls'][0]['arguments'] == {'x': 1}

    # An id made elsewhere (another device) is stored as given.
    synced = Session(id='made-on-another-device', agent_id='agent-2')
    await synced.save()
    assert (await Session.get('made-on-another-device')).agent_id == 'agent-2'


async def test_text_field_that_looks_like_json_stays_text(tmp_path):
    await _sqlite(tmp_path / 't2.db')

    from cognitrix.sessions.base import Session

    await Session.create_table_async()
    session = Session(agent_id='["not", "a", "list", "field"]')
    await session.save()

    loaded = await Session.find_one({'id': session.id})
    assert loaded is not None
    assert loaded.agent_id == '["not", "a", "list", "field"]'


@pytest.fixture
def database_file(tmp_path, monkeypatch):
    from cognitrix.config import settings

    path = tmp_path / 'cognitrix.db'
    config = {**settings.get_database_config(), 'type': 'sqlite', 'name': str(path)}
    monkeypatch.setattr(settings, 'get_database_config', lambda: config)
    return path


@pytest.mark.sqlite_only
async def test_fresh_database_starts_with_every_table(database_file):
    from odbms import DBMS

    from cognitrix import config
    from cognitrix.models.user import User
    from cognitrix.tasks.run import TaskRun

    await config.initialize_database()
    await config.initialize_database()  # every start runs it again

    tables = set(await DBMS.Database.tables())
    assert {'users', 'agents', 'sessions', 'task_runs', 'task_run_events', 'task_run_steps',
            'task_run_phase_metrics', 'session_ownerships'} <= tables
    assert not {'taskruns', 'taskrunevents', 'paireddevices'} & tables

    raw = sqlite3.connect(database_file)
    try:
        assert raw.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        id_type = [row[2] for row in raw.execute(f'PRAGMA table_info({TaskRun.table_name()})') if row[1] == 'id']
        indexes = {row[1] for row in raw.execute(f'PRAGMA index_list({TaskRun.table_name()})')}
    finally:
        raw.close()
    assert id_type == ['TEXT']
    assert {'ix_task_runs_task_created', 'ix_task_runs_status_lease'} <= indexes

    user = await User(name='Ada', email='ada@example.com', password='x').save()
    assert isinstance(user.id, str) and len(user.id) >= 32


@pytest.mark.sqlite_only
async def test_database_from_an_earlier_version_is_set_aside(database_file, caplog):
    from odbms import DBMS

    from cognitrix import config
    from cognitrix.models.user import User

    old = sqlite3.connect(database_file)
    # odbms 0.5 put created_at, updated_at and id last.
    old.execute('CREATE TABLE users (name TEXT, email TEXT, created_at TEXT, updated_at TEXT, id TEXT)')
    old.execute("INSERT INTO users (name, email) VALUES ('Old', 'old@example.com')")
    old.commit()
    old.close()

    with caplog.at_level('WARNING', logger='cognitrix.log'):
        await config.initialize_database()

    kept = database_file.with_name(database_file.name + config.OLD_DATABASE_SUFFIX)
    assert kept.is_file()
    assert str(kept) in caplog.text
    kept_rows = sqlite3.connect(kept)
    try:
        assert kept_rows.execute('SELECT name FROM users').fetchall() == [('Old',)]
    finally:
        kept_rows.close()
    assert await User.all() == []
    assert 'task_runs' in await DBMS.Database.tables()

    # The next start finds the new database and leaves both files alone.
    await config.initialize_database()
    assert not kept.with_name(kept.name + '-2').exists()


async def test_server_database_from_an_earlier_version_refuses_to_start(monkeypatch):
    from odbms import LegacySchemaError

    from cognitrix import config
    from cognitrix.config import settings

    async def nothing():
        return None

    async def refuse():
        raise LegacySchemaError('old layout')

    shown = {**settings.get_database_config(), 'type': 'postgresql', 'name': 'cognitrix'}
    monkeypatch.setattr(settings, 'get_database_config', lambda: shown)
    monkeypatch.setattr(config, '_connect_database', nothing)
    monkeypatch.setattr(config, '_ensure_schema', refuse)

    with pytest.raises(RuntimeError, match='starts with a new database'):
        await config.initialize_database()


def test_raw_sql_numbers_named_parameters_for_postgresql():
    from types import SimpleNamespace

    from cognitrix.db import sql

    postgres = SimpleNamespace(dbms='postgresql', adapt=lambda value: value)
    statement, values = sql._bind(
        postgres,
        'UPDATE t SET a = %(a)s, b = %(b)s WHERE id = %(id)s AND a <> %(a)s',
        {'id': 'row', 'a': 1, 'b': [1, 2]},
    )
    assert statement == 'UPDATE t SET a = $1, b = $2 WHERE id = $3 AND a <> $1'
    assert values == [1, [1, 2], 'row']

    sqlite = SimpleNamespace(dbms='sqlite', adapt=lambda value: 'json' if isinstance(value, list) else value)
    statement, values = sql._bind(sqlite, 'UPDATE t SET b = :b WHERE id = :id', {'id': 'row', 'b': [1]})
    assert statement == 'UPDATE t SET b = :b WHERE id = :id'
    assert values == {'id': 'row', 'b': 'json'}


@pytest.mark.parametrize(('dbms', 'expected'), [
    ('sqlite', None), ('mongodb', None), ('postgresql', 'created_at'), ('mysql', 'created_at'),
])
@pytest.mark.asyncio
async def test_unsorted_reads_come_oldest_first_on_server_sql(monkeypatch, dbms, expected):
    from types import SimpleNamespace

    from odbms import Model as OdbmsModel

    from cognitrix.models.user import User

    seen = []

    async def find_many(conditions=None, eager_load=None, skip=0, limit=None, sort=None):
        seen.append(sort)
        return []

    monkeypatch.setattr(OdbmsModel, 'find_many', find_many)
    monkeypatch.setattr(User, '_db', classmethod(lambda cls: SimpleNamespace(dbms=dbms)))

    await User.find({'name': 'a'})
    await User.find({'name': 'a'}, sort='-name')

    assert seen == [expected, '-name']
