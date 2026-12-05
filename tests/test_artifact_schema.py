import pytest
from types import SimpleNamespace


async def _sqlite(tmp_path):
    from odbms import DBMS

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'schema.db'))
    return DBMS


def _no_base_table(monkeypatch, created=None):
    """The base class makes no table, so only the model's own indexes run."""
    from odbms import Model

    async def create_base(cls):
        if created is not None:
            created.append(('base', cls))

    monkeypatch.setattr(Model, 'create_table_async', classmethod(create_base))


async def test_ensure_schema_creates_the_document_and_artifact_tables(tmp_path):
    from cognitrix import config
    from cognitrix.artifacts import Artifact, DocumentArtifact

    DBMS = await _sqlite(tmp_path)
    await config._ensure_schema()

    tables = await DBMS.Database.tables()
    assert DocumentArtifact.table_name() in tables
    assert Artifact.table_name() in tables


async def test_ensure_schema_fails_startup_when_document_journal_is_unavailable(tmp_path, monkeypatch):
    from cognitrix import config
    from cognitrix.artifacts import DocumentArtifact

    async def fail_document_table(cls):
        raise RuntimeError('document journal unavailable')

    await _sqlite(tmp_path)
    monkeypatch.setattr(DocumentArtifact, 'create_table_async', classmethod(fail_document_table))

    with pytest.raises(RuntimeError, match='document journal unavailable'):
        await config._ensure_schema()


@pytest.mark.sqlite_only
async def test_ensure_schema_adds_columns_a_model_gained(tmp_path):
    from cognitrix import config
    from cognitrix.artifacts import Artifact

    DBMS = await _sqlite(tmp_path)
    table = Artifact.table_name()
    await DBMS.Database.query(f'CREATE TABLE {table} (id TEXT PRIMARY KEY, name TEXT)')

    await config._ensure_schema()

    columns = set(await DBMS.Database.columns(table))
    assert set(Artifact.model_fields) <= columns


@pytest.mark.sqlite_only
async def test_document_schema_creates_unique_storage_and_recovery_indexes(tmp_path):
    from cognitrix.artifacts import DocumentArtifact

    DBMS = await _sqlite(tmp_path)
    await DocumentArtifact.create_table_async()

    table = DocumentArtifact.table_name()
    rows = await DBMS.Database.query(f'PRAGMA index_list({table})')
    indexes = {row['name']: row for row in rows}

    assert indexes[f'ux_{table}_storage_key']['unique'] == 1
    assert f'ix_{table}_owner' in indexes
    assert f'ix_{table}_reconcile' in indexes
    assert f'ix_{table}_promotion_token' in indexes


async def test_a_document_saved_under_its_own_id_is_inserted_then_updated(tmp_path):
    from cognitrix.artifacts import DocumentArtifact

    await _sqlite(tmp_path)
    await DocumentArtifact.create_table_async()
    fields = {name: 'x' for name, info in DocumentArtifact.model_fields.items()
              if info.is_required() and name != 'id'}

    document = DocumentArtifact(id='doc-1', **fields)
    await document.save()
    assert (await DocumentArtifact.get('doc-1')) is not None

    document.status = 'ready'
    await document.save()
    assert await DocumentArtifact.count() == 1
    assert (await DocumentArtifact.get('doc-1')).status == 'ready'


async def test_document_schema_creates_mongodb_indexes(monkeypatch):
    from odbms import DBMS

    from cognitrix.artifacts import DocumentArtifact

    created = []

    class Collection:
        async def create_index(self, keys, **kwargs):
            created.append((keys, kwargs))

    class MongoDatabase:
        def __getitem__(self, _table):
            return Collection()

    _no_base_table(monkeypatch, created)
    monkeypatch.setattr(DBMS, 'Database', SimpleNamespace(dbms='mongodb', db=MongoDatabase()))

    await DocumentArtifact.create_table_async()

    table = DocumentArtifact.table_name()
    assert created == [
        ('base', DocumentArtifact),
        ([('storage_key', 1)], {
            'name': f'ux_{table}_storage_key',
            'unique': True,
        }),
        ([('session_id', 1), ('user_id', 1), ('agent_id', 1)], {
            'name': f'ix_{table}_owner',
        }),
        ([('status', 1), ('expires_at', 1)], {
            'name': f'ix_{table}_reconcile',
        }),
        ([('promotion_token', 1)], {
            'name': f'ix_{table}_promotion_token',
        }),
    ]


async def test_document_schema_creates_mysql_indexes_idempotently(monkeypatch):
    from odbms import DBMS

    from cognitrix.artifacts import DocumentArtifact

    existing = set()
    creates = []

    async def query(statement, params=None):
        if statement.startswith('SELECT 1 FROM information_schema.statistics'):
            return [{'1': 1}] if params[1] in existing else []
        creates.append(statement)
        existing.add(statement.split(' INDEX ', 1)[1].split(' ON ', 1)[0])
        return 0

    _no_base_table(monkeypatch)
    monkeypatch.setattr(DBMS, 'Database', SimpleNamespace(dbms='mysql', query=query))

    await DocumentArtifact.create_table_async()
    await DocumentArtifact.create_table_async()

    table = DocumentArtifact.table_name()
    assert creates == [
        f'CREATE UNIQUE INDEX ux_{table}_storage_key '
        f'ON {table} (storage_key(191))',
        f'CREATE INDEX ix_{table}_owner '
        f'ON {table} (session_id(191), user_id(191), agent_id(191))',
        f'CREATE INDEX ix_{table}_reconcile '
        f'ON {table} (status(32), expires_at(64))',
        f'CREATE INDEX ix_{table}_promotion_token '
        f'ON {table} (promotion_token(64))',
    ]


async def test_document_schema_rejects_an_unsupported_backend(monkeypatch):
    from odbms import DBMS

    from cognitrix.artifacts import DocumentArtifact

    _no_base_table(monkeypatch)
    monkeypatch.setattr(DBMS, 'Database', SimpleNamespace(dbms='unknown'))

    with pytest.raises(RuntimeError, match='Unsupported document metadata backend'):
        await DocumentArtifact.create_table_async()
