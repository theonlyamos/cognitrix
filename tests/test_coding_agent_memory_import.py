"""One-click memory import from the coding agent CLIs (Settings › Memory).

- Each CLI's home-folder instruction and memory files are found where the
  CLI keeps them (env overrides too); a project's own files are never read.
- A file two CLIs share is read once; caps keep one import bounded.
- A paired PC reads them only with its files power, and only those files.
- The facts wait for the person's OK, and the result says what came from where.
- A hosted server never reads its own home folder.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix.memory import harness_import, harness_sources, importer


@pytest.fixture(autouse=True)
def _no_gateway(monkeypatch):
    """No Helicone key unless a test turns it on (the machine running tests may have one)."""
    from cognitrix.config import settings

    # Patched on the class: undoing a patch on the instance would leave the
    # real method on the instance, hiding later class patches (test_health).
    real = type(settings).has_api_key
    monkeypatch.setattr(type(settings), 'has_api_key',
                        lambda self, name: False if name == 'helicone' else real(self, name))


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def _fake_home(home: Path) -> Path:
    _write(home / '.claude' / 'CLAUDE.md', '- Prefers short answers.')
    _write(home / '.claude' / 'rules' / 'style.md', '- Uses British spelling.')
    _write(home / '.claude' / 'projects' / '-work-app' / 'memory' / 'MEMORY.md', '- Works on a Python app.')
    _write(home / '.claude' / 'projects' / '-work-app' / 'memory' / 'testing.md', '- Runs pytest before commits.')
    _write(home / '.codex' / 'AGENTS.md', '- Uses pnpm, not npm.')
    _write(home / '.codex' / 'memories_v2' / 'memory_summary.md', '- Lives in Accra.')
    _write(home / '.gemini' / 'GEMINI.md', '## Gemini Added Memories\n- Likes dark themes.')
    _write(home / '.gemini' / 'config' / 'rules' / 'r.md', '---\ntrigger: always\n---\n- Never force-push.')
    _write(home / '.copilot' / 'copilot-instructions.md', '- Writes tests first.')
    _write(home / '.copilot' / 'instructions' / 'py.instructions.md', '- Uses type hints.')
    _write(home / '.config' / 'opencode' / 'AGENTS.md', '- Prefers Rust for CLIs.')
    # A project's own file is never read.
    _write(home / 'code' / 'app' / 'AGENTS.md', '- PROJECT ONLY')
    return home


def _by_key(result):
    return {h['harness']: h for h in result['harnesses']}


def test_every_cli_is_found_where_it_keeps_memory(tmp_path):
    result = harness_sources.scan(_fake_home(tmp_path), env={})
    found = _by_key(result)
    assert [f['path'] for f in found['claude-code']['files']] == [
        '~/.claude/CLAUDE.md', '~/.claude/rules/style.md',
        '~/.claude/projects/-work-app/memory/MEMORY.md', '~/.claude/projects/-work-app/memory/testing.md']
    assert [f['path'] for f in found['codex']['files']] == ['~/.codex/AGENTS.md', '~/.codex/memories_v2/memory_summary.md']
    assert [f['path'] for f in found['gemini-cli']['files']] == ['~/.gemini/GEMINI.md']
    assert {f['path'] for f in found['copilot-cli']['files']} == {
        '~/.copilot/copilot-instructions.md', '~/.copilot/instructions/py.instructions.md'}
    assert [f['path'] for f in found['opencode']['files']] == ['~/.config/opencode/AGENTS.md']
    # Antigravity shares ~/.gemini/GEMINI.md with Gemini CLI: listed, read once.
    agy = found['antigravity-cli']['files']
    assert agy[0]['path'] == '~/.gemini/GEMINI.md' and agy[0]['shared'] is True and 'text' not in agy[0]
    assert agy[1]['path'] == '~/.gemini/config/rules/r.md' and 'force-push' in agy[1]['text']
    assert 'PROJECT ONLY' not in json.dumps(result)
    assert all(h['installed'] for h in result['harnesses'])


def test_env_overrides_and_gemini_context_file_name(tmp_path):
    _write(tmp_path / 'cc' / 'CLAUDE.md', 'from override')
    _write(tmp_path / '.claude' / 'CLAUDE.md', 'default place')
    _write(tmp_path / '.gemini' / 'settings.json', json.dumps({'context': {'fileName': ['AGENTS.md']}}))
    _write(tmp_path / '.gemini' / 'AGENTS.md', 'gemini agents file')
    result = _by_key(harness_sources.scan(tmp_path, env={'CLAUDE_CONFIG_DIR': str(tmp_path / 'cc')}))
    assert [f['text'] for f in result['claude-code']['files']] == ['from override']
    assert [f['path'] for f in result['gemini-cli']['files']] == ['~/.gemini/AGENTS.md']


def test_listing_opens_no_file_and_shows_every_file(tmp_path, monkeypatch):
    big1 = _write(tmp_path / '.claude' / 'CLAUDE.md', 'x' * 11_000)
    _write(tmp_path / '.claude' / 'rules' / 'a.md', 'y' * 11_000)
    _write(tmp_path / '.claude' / 'rules' / 'b.md', 'z' * 300)
    opened = []
    real_read = harness_sources._read
    monkeypatch.setattr(harness_sources, '_read', lambda p: opened.append(p) or real_read(p))
    listing = harness_sources.scan(tmp_path, env={}, with_text=False)
    assert opened == []  # metadata only
    files = _by_key(listing)['claude-code']['files']
    assert {f['path']: f['bytes'] for f in files} == {
        '~/.claude/CLAUDE.md': 11_000, '~/.claude/rules/a.md': 11_000, '~/.claude/rules/b.md': 300}
    assert listing['limits'] == {'file': 12_000, 'harness': 20_000, 'total': 60_000}

    # The budget counts only what was picked: one 11k file alone is read whole.
    read = harness_sources.scan(tmp_path, env={}, only=['~/.claude/rules/a.md'])
    got = _by_key(read)['claude-code']['files']
    assert [f['path'] for f in got] == ['~/.claude/rules/a.md'] and got[0]['chars'] == 11_000
    assert all(p.name == 'a.md' for p in opened)
    assert big1.exists()


def test_reading_is_capped(tmp_path, monkeypatch):
    _write(tmp_path / '.claude' / 'CLAUDE.md', 'x' * 50_000)
    _write(tmp_path / '.codex' / 'AGENTS.md', 'y' * 50_000)
    full = harness_sources.scan(tmp_path, env={})
    claude = _by_key(full)['claude-code']['files'][0]
    assert claude['chars'] <= harness_sources.FILE_CHARS + 100
    monkeypatch.setattr(harness_sources, 'TOTAL_CHARS', 15_000)
    capped = harness_sources.scan(tmp_path, env={})
    assert capped['chars'] <= 15_000 + 100


def test_nothing_there_finds_nothing(tmp_path):
    result = harness_sources.scan(tmp_path, env={})
    assert harness_sources.found(result) == []
    assert not any(h['installed'] for h in result['harnesses'])


async def test_a_paired_pc_reads_them_only_with_its_files_power(tmp_path, monkeypatch):
    from cognitrix.computer.paired import HARNESS_MEMORY
    from cognitrix.computer.paired.connector import run_call

    _fake_home(tmp_path)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    for var in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'COPILOT_HOME', 'XDG_CONFIG_HOME'):
        monkeypatch.delenv(var, raising=False)

    listed = {'action': 'list'}
    refused = await run_call({'powers': ['commands']}, {'id': 'a', 'tool': HARNESS_MEMORY, 'args': listed})
    assert refused['ok'] is False and refused['error'] == 'no_files'
    paused = await run_call({'powers': ['files'], 'paused': True}, {'id': 'b', 'tool': HARNESS_MEMORY, 'args': listed})
    assert paused['error'] == 'paused'

    # No shared folders needed: it reads only the CLIs' own files. Listing sends no text.
    reply = await run_call({'powers': ['files'], 'folders': []}, {'id': 'c', 'tool': HARNESS_MEMORY, 'args': listed})
    assert reply['ok'] is True and 'Prefers short answers' not in reply['text']
    assert '~/.claude/CLAUDE.md' in reply['text']
    # A read needs the picked files; it never reads everything.
    for args in ({}, {'action': 'read'}, {'preview': False}):
        bad = await run_call({'powers': ['files']}, {'id': 'd', 'tool': HARNESS_MEMORY, 'args': args})
        assert bad['ok'] is False and bad['error'] == 'bad_call'
    read = await run_call({'powers': ['files']}, {'id': 'e', 'tool': HARNESS_MEMORY,
                                                  'args': {'action': 'read', 'only': ['~/.claude/CLAUDE.md']}})
    assert 'Prefers short answers' in read['text'] and 'pnpm' not in read['text']


def test_the_first_call_name_is_retired_so_older_pcs_refuse():
    # A connector from the first version knew '__harness_memory__' and read every file,
    # ignoring a selection. The server never sends that name now; an older PC refuses the new one.
    from cognitrix.computer import paired
    assert paired.HARNESS_MEMORY != '__harness_memory__'
    assert paired.tool_power(paired.HARNESS_MEMORY) is None


class _FakeLLM:
    provider = 'anthropic'
    model = 'claude-haiku-5-5'
    base_url = 'https://api.anthropic.com/v1/'

    def __init__(self):
        self.seen: list[str] = []
        self.material: list[str] = []

    async def __call__(self, messages, stream=False):
        material = messages[-1]['content']
        self.seen.append(messages[0]['content'])
        self.material.append(material)
        facts = [line[2:].strip() for line in material.splitlines() if line.startswith('- ')]
        return SimpleNamespace(error=None, llm_response=json.dumps(facts))


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, _patch_odbms_sqlite

    db_file = str(tmp_path / 'memory.db')
    if hasattr(DBMS, 'initialize_async'):
        await DBMS.initialize_async('sqlite', database=db_file)
    else:
        DBMS.initialize('sqlite', database=db_file)
    _patch_odbms_sqlite()
    await _ensure_schema()
    yield


async def _user():
    from cognitrix.models import User

    await User(name='Ama', email='ama@example.com', password='x' * 20).save()
    return await User.find_one({'email': 'ama@example.com'})


async def test_import_on_the_desktop_proposes_facts_per_cli(db, tmp_path, monkeypatch):
    from cognitrix.memory import saved

    home = _fake_home(tmp_path / 'home')
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    for var in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'COPILOT_HOME', 'XDG_CONFIG_HOME'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    llm = _FakeLLM()

    async def fake_llm(user_id):
        return llm
    monkeypatch.setattr(importer, '_llm', fake_llm)

    user = await _user()
    preview = await harness_import.preview(str(user.id))
    assert preview['local'] is True
    reader = preview['reader']
    assert reader['model'] == 'claude-haiku-5-5' and reader['provider_label'] == 'Anthropic'
    assert reader['route'] == [{'name': 'Anthropic', 'host': 'api.anthropic.com', 'on_device': False}]
    assert reader['on_device'] is False and preview['server_on_device'] is True
    assert llm.seen == []  # looking sends nothing
    local = preview['computers'][0]
    assert local['id'] == 'local'
    labels = [h['label'] for h in local['found']]
    assert labels == ['Claude Code', 'Codex', 'Gemini CLI', 'GitHub Copilot CLI', 'OpenCode', 'Antigravity CLI']
    assert 'text' not in json.dumps(local) and 'Prefers' not in json.dumps(local)
    paths = [f['path'] for h in local['found'] for f in h['files'] if not f.get('shared')]

    # A model change after the preview: refused, nothing sent.
    with pytest.raises(importer.ImportFailed, match='changed'):
        await harness_import.run(str(user.id), [{'computer': 'local', 'paths': paths}], use_model=True,
                                 reader_key='anthropic/claude-haiku-5-5#stale')
    assert llm.seen == []

    # Untick the private rules file: never read, never sent.
    kept = [p for p in paths if p != '~/.claude/rules/style.md']
    result = await harness_import.run(str(user.id), [{'computer': 'local', 'paths': kept}], use_model=True,
                                      reader_key=preview['reader']['key'])
    assert 'British spelling' not in ''.join(llm.material)
    assert result['proposed'] >= 9 and result['reader']['provider'] == 'anthropic'
    by_label = {s['label']: s['proposed'] for s in result['sources']}
    assert by_label['Claude Code'] == 3 and by_label['Codex'] == 2
    assert 'coding agent CLIs' in llm.seen[0]  # the model is told what it's reading
    assert llm.backup_provider == 'none'  # no automatic switch to a provider nobody reviewed
    rows = await saved.list_memories(str(user.id))
    assert rows and all(r.pending and r.source == 'import' for r in rows)
    assert 'Prefers short answers.' in {r.content for r in rows}
    assert 'Uses British spelling.' not in {r.content for r in rows}

    again = await harness_import.run(str(user.id), [{'computer': 'local', 'paths': kept}], use_model=True,
                                     reader_key=preview['reader']['key'])
    assert again['proposed'] == 0 and again['duplicates'] >= 9


async def test_on_device_reading_sends_nothing_to_a_model(db, tmp_path, monkeypatch):
    from cognitrix.memory import saved

    home = _fake_home(tmp_path / 'home')
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    for var in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'COPILOT_HOME', 'XDG_CONFIG_HOME'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    llm = _FakeLLM()

    async def fake_llm(user_id):
        return llm
    monkeypatch.setattr(importer, '_llm', fake_llm)
    user = await _user()
    result = await harness_import.run(str(user.id), [{'computer': 'local', 'paths': ['~/.codex/AGENTS.md']}],
                                      use_model=False)
    assert llm.seen == [] and result['read_by'] == 'lines' and result['reader'] is None
    assert {r.content for r in await saved.list_memories(str(user.id))} == {'Uses pnpm, not npm.'}
    with pytest.raises(importer.ImportFailed, match='Pick at least one'):
        await harness_import.run(str(user.id), [], use_model=False)


def test_who_reads_names_every_address_on_the_way(monkeypatch):
    from cognitrix.config import settings

    view = harness_import.reader_view
    ollama = view(SimpleNamespace(provider='ollama', model='llama4', base_url='http://localhost:11434/v1'))
    assert ollama['on_device'] is True and ollama['route'] == [
        {'name': 'This computer', 'host': 'localhost:11434', 'on_device': True}]
    remote = view(SimpleNamespace(provider='ollama', model='m', base_url='https://gpu.example.com/v1'))
    assert remote['on_device'] is False and remote['route'][0]['host'] == 'gpu.example.com'
    assert remote['key'] != ollama['key']  # another endpoint is another destination
    assert view(SimpleNamespace(provider='claude-code', model='claude-sonnet-5-5', base_url='')) is None
    assert view(None) is None

    # A localhost OpenAI-compatible endpoint behind Helicone is not "on this computer".
    local_api = SimpleNamespace(provider='openai', model='m', base_url='http://127.0.0.1:1234/v1')
    direct = view(local_api)
    assert direct['on_device'] is True
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, name: name == 'helicone')
    gated = view(local_api)
    assert gated['on_device'] is False
    assert [r['name'] for r in gated['route']] == ['Helicone gateway', 'This computer']
    assert gated['key'] != direct['key']  # turning the gateway on needs a new review


async def test_a_cli_reader_is_swapped_for_a_model_that_can_run_here(monkeypatch):
    from cognitrix.providers import side

    cli = SimpleNamespace(provider='claude-code', model='claude-sonnet-5-5', base_url='')
    api = SimpleNamespace(provider='anthropic', model='claude-sonnet-5-5', base_url='https://api.anthropic.com/v1/')

    async def fake_llm(user_id):
        return cli
    monkeypatch.setattr(importer, '_llm', fake_llm)
    monkeypatch.setattr(side, 'background_llm', lambda llm: (api, ''))
    assert await harness_import.reader_llm('u') is api
    monkeypatch.setattr(side, 'background_llm', lambda llm: (None, 'no key'))
    assert await harness_import.reader_llm('u') is None


def test_the_reviewed_model_never_falls_back_to_another_provider():
    from cognitrix.providers import backup
    from cognitrix.providers.base import LLM

    llm = LLM(provider='ollama', model='llama4', backup_provider='openai', backup_model='gpt-6.2-sol')
    safe = harness_import._without_backup(llm)
    assert safe.backup_provider == 'none' and llm.backup_provider == 'openai'
    assert backup.backup_for(safe) is None


async def test_a_hosted_server_never_reads_its_own_home(db, tmp_path, monkeypatch):
    _fake_home(tmp_path)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    user = await _user()
    async def no_llm(user_id):
        return None
    monkeypatch.setattr(importer, '_llm', no_llm)
    shown = await harness_import.preview(str(user.id))
    assert shown['computers'] == [] and shown['local'] is False and shown['reader'] is None
    with pytest.raises(importer.ImportFailed, match="can't read files on your computer"):
        await harness_import.run(str(user.id), [{'computer': 'local', 'paths': ['~/.claude/CLAUDE.md']}],
                                 use_model=False)


async def test_paired_pcs_are_read_and_unreachable_ones_named(db, monkeypatch):
    from cognitrix.computer.paired import store
    from cognitrix.computer.paired.hub import DeviceUnavailable, hub

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    pcs = [SimpleNamespace(id='pc1', name='Work PC', client='desktop'),
           SimpleNamespace(id='pc2', name='Laptop', client='cli'),
           SimpleNamespace(id='pc3', name='Old PC', client='cli'),
           SimpleNamespace(id='br', name='Chrome', client='browser')]

    async def devices_of(user_id):
        return pcs
    monkeypatch.setattr(store, 'devices_of', devices_of)
    calls = []

    async def call(device_id, tool, args, *, power, timeout=0, ctx=None):
        calls.append((device_id, tool, power))
        assert device_id != 'br'  # never the browser
        if device_id == 'pc2':
            raise DeviceUnavailable('offline')
        if device_id == 'pc3':
            return "Error: __harness_memory__ doesn't run on a paired PC."
        assert args == {'action': 'read', 'only': ['~/.codex/AGENTS.md']}
        # Even if a (older) PC sent more than was picked, only the picked file is used.
        return json.dumps({'harnesses': [{'harness': 'codex', 'label': 'Codex', 'installed': True,
                                          'files': [{'path': '~/.codex/AGENTS.md', 'chars': 20,
                                                     'text': '- Uses pnpm, not npm.'},
                                                    {'path': '~/.codex/memories/x.md', 'chars': 20,
                                                     'text': '- Secret plan.'}]}], 'chars': 40})
    monkeypatch.setattr(hub, 'call', call)

    async def no_llm(user_id):
        return None
    monkeypatch.setattr(importer, '_llm', no_llm)

    user = await _user()
    pick = [{'computer': d, 'paths': ['~/.codex/AGENTS.md']} for d in ('pc1', 'pc2', 'pc3')]
    result = await harness_import.run(str(user.id), pick, use_model=False)
    assert {c[0] for c in calls} == {'pc1', 'pc2', 'pc3'}
    assert all(c[2] == 'files' for c in calls)
    assert result['proposed'] == 1 and result['sources'][0]['where'] == 'Work PC'
    with pytest.raises(importer.ImportFailed, match='no longer paired'):
        await harness_import.run(str(user.id), [{'computer': 'br', 'paths': ['~/.codex/AGENTS.md']}], use_model=False)
    errors = {c['where']: c.get('error') for c in result['computers']}
    assert errors == {'Work PC': None, 'Laptop': 'offline', 'Old PC': 'update Cognitrix on that PC to read from it'}


async def test_a_pc_answer_stays_whole_json_under_the_hub_limit(tmp_path, monkeypatch):
    from cognitrix.computer import paired
    from cognitrix.computer.paired import HARNESS_MEMORY
    from cognitrix.computer.paired import connector as conn

    _write(tmp_path / '.claude' / 'CLAUDE.md', '记' * 11_000)
    _write(tmp_path / '.codex' / 'AGENTS.md', '"\\' * 5_000)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    for var in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'COPILOT_HOME', 'XDG_CONFIG_HOME'):
        monkeypatch.delenv(var, raising=False)
    both = {'action': 'read', 'only': ['~/.claude/CLAUDE.md', '~/.codex/AGENTS.md']}
    reply = await conn.run_call({'powers': ['files']}, {'id': 'a', 'tool': HARNESS_MEMORY, 'args': both})
    assert '记' in reply['text']  # not escaped to \\uXXXX
    monkeypatch.setattr(conn, 'MAX_RESULT_CHARS', 20_000)
    reply = await conn.run_call({'powers': ['files']}, {'id': 'b', 'tool': HARNESS_MEMORY, 'args': both})
    assert len(reply['text']) <= 20_000
    data = json.loads(reply['text'])
    assert data['harnesses'][0]['files'][0]['text'].startswith('记')
    assert paired.MAX_RESULT_CHARS == 200_000


async def test_a_pc_reads_only_the_picked_files(tmp_path, monkeypatch):
    from cognitrix.computer.paired import HARNESS_MEMORY
    from cognitrix.computer.paired.connector import run_call

    _fake_home(tmp_path)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    for var in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'COPILOT_HOME', 'XDG_CONFIG_HOME'):
        monkeypatch.delenv(var, raising=False)
    reply = await run_call({'powers': ['files']}, {'id': 'a', 'tool': HARNESS_MEMORY,
                                                   'args': {'action': 'read', 'only': ['~/.codex/AGENTS.md']}})
    data = json.loads(reply['text'])
    read = [f['path'] for h in data['harnesses'] for f in h['files']]
    assert read == ['~/.codex/AGENTS.md'] and data['chars'] == len('- Uses pnpm, not npm.')
