"""Starting quickly: what the engine no longer loads or waits for at start."""
import copy
import json
import subprocess
import sys
import textwrap

import pytest

from cognitrix.common import lazy, warmup


def test_lazy_module_imports_on_first_use(tmp_path, monkeypatch):
    (tmp_path / 'slow_library_for_test.py').write_text('VALUE = 7\n', encoding='utf-8')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, 'slow_library_for_test', raising=False)

    module = lazy.lazy_module('slow_library_for_test')
    assert 'slow_library_for_test' not in sys.modules, 'naming it must not import it'
    assert 'not loaded yet' in repr(module)

    assert module.VALUE == 7
    real = sys.modules['slow_library_for_test']
    module.VALUE = 9  # what monkeypatch.setattr does to a library in tests
    assert real.VALUE == 9
    del module.VALUE
    assert not hasattr(real, 'VALUE')
    assert 'not loaded yet' not in repr(module)
    sys.modules.pop('slow_library_for_test', None)


def test_starting_the_app_leaves_the_slow_libraries_for_later():
    """The API app must import without the libraries that are loaded on first use."""
    code = textwrap.dedent('''
        import json, sys
        import cognitrix.api.main  # noqa: F401
        slow = ['openai', 'anthropic', 'chromadb', 'mcp', 'PIL.Image', 'bs4', 'pymupdf', 'regex', 'spake2']
        print(json.dumps([name for name in slow if name in sys.modules]))
    ''')
    out = subprocess.run(
        [sys.executable, '-W', 'ignore', '-c', code], capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []


def test_table_names_are_the_same_without_the_slow_checks():
    import inflect
    import typeguard

    from cognitrix.db import _plural

    before = typeguard.typechecked
    _plural.load()
    assert typeguard.typechecked is before, 'the real decorator is put back'

    engine = inflect.engine()
    assert [engine.plural(word) for word in ('task_run', 'chat_index', 'memory', 'person')] == [
        'task_runs', 'chat_indexes', 'memories', 'people',
    ]
    from cognitrix.models.user import User
    assert User.table_name() == 'users'


def test_inflect_loads_without_typeguard_wrapping_it():
    code = textwrap.dedent('''
        import typeguard
        calls = []
        real = typeguard.typechecked
        def counting(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)
        typeguard.typechecked = counting
        from cognitrix.db import _plural
        _plural.load()
        import inflect
        assert typeguard.typechecked is counting
        print(len(calls), inflect.engine().plural('agent'))
    ''')
    out = subprocess.run([sys.executable, '-W', 'ignore', '-c', code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.split() == ['0', 'agents']


@pytest.fixture
def fresh_warmup(tmp_path, monkeypatch):
    monkeypatch.setattr(warmup, '_started', False)
    monkeypatch.setattr(warmup, '_done', warmup.threading.Event())
    monkeypatch.setattr(warmup, '_used_path', lambda: tmp_path / 'warmup.json')
    monkeypatch.setattr(warmup, 'PAUSE_SECONDS', 0)
    monkeypatch.setattr(warmup, 'LIBRARIES_AFTER_SECONDS', 0)
    return tmp_path / 'warmup.json'


def test_warmup_imports_in_the_background_once(fresh_warmup, tmp_path, monkeypatch):
    (tmp_path / 'warm_library_for_test.py').write_text('X = 1\n', encoding='utf-8')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, 'warm_library_for_test', raising=False)

    thread = warmup.start(libraries=('warm_library_for_test', 'no_such_library_at_all'), remember=False)
    thread.join(10)
    assert warmup.finished() and 'warm_library_for_test' in sys.modules
    assert warmup.start(libraries=('json',), remember=False) is None, 'a second start does nothing'
    sys.modules.pop('warm_library_for_test', None)


def test_warmup_works_out_the_routes_ahead_of_the_first_request(fresh_warmup):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    router = APIRouter()

    @router.get('/things')
    async def things():
        return {'ok': True}

    app = FastAPI()
    app.include_router(router, prefix='/api')
    warmup.start(app, libraries=(), remember=False).join(10)
    assert warmup.finished()
    assert TestClient(app).get('/api/things').json() == {'ok': True}


def test_warmup_remembers_which_optional_libraries_were_used(fresh_warmup, monkeypatch):
    assert warmup.used_last_time() == ()
    monkeypatch.setitem(sys.modules, 'anthropic', object())
    monkeypatch.delitem(sys.modules, 'chromadb', raising=False)
    warmup._remember()
    assert 'anthropic' in json.loads(fresh_warmup.read_text(encoding='utf-8'))
    assert 'anthropic' in warmup.used_last_time() and 'chromadb' not in warmup.used_last_time()

    fresh_warmup.write_text('{"not": "a list"}', encoding='utf-8')
    assert warmup.used_last_time() == ()
    fresh_warmup.write_text(json.dumps(['anthropic', 'os']), encoding='utf-8')
    assert warmup.used_last_time() == ('anthropic',), 'only libraries on the list are loaded early'


def test_health_is_answered_before_the_api_routes():
    """/health is how the desktop app learns the engine is up: it must match first."""
    from cognitrix.api.main import app

    names = [getattr(route, 'path', None) for route in app.router.routes]
    first_included = next(i for i, route in enumerate(app.router.routes) if getattr(route, 'path', None) is None)
    assert '/health' in names and names.index('/health') < first_included


def test_queue_choice_does_not_wait_for_a_redis_nobody_set_up(monkeypatch):
    from cognitrix import celery_worker

    probes = []

    def probe(timeout=2.0):
        probes.append(timeout)
        return False

    monkeypatch.setattr(celery_worker, '_redis_reachable', probe)
    monkeypatch.setattr(celery_worker, '_CONFIGURED_BROKER', '')
    monkeypatch.delenv('CELERY_FORCE_FILESYSTEM', raising=False)

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    assert celery_worker._use_filesystem_broker() is True and probes == [], 'the desktop app never looks'

    monkeypatch.delenv('COGNITRIX_DESKTOP')
    assert celery_worker._use_filesystem_broker() is True
    assert probes == [celery_worker._UNSET_BROKER_PROBE_SECONDS] and probes[0] <= 0.5

    monkeypatch.setattr(celery_worker, '_redis_reachable', lambda timeout=2.0: True)
    assert celery_worker._use_filesystem_broker() is False, 'a Redis found on this machine is still used'

    monkeypatch.setattr(celery_worker, '_redis_reachable', probe)
    monkeypatch.setattr(celery_worker, '_CONFIGURED_BROKER', 'redis://queue:6379/0')
    probes.clear()
    assert celery_worker._use_filesystem_broker() is False and probes == [], 'a queue set in Settings is used as is'

    monkeypatch.setenv('CELERY_FORCE_FILESYSTEM', '1')
    assert celery_worker._use_filesystem_broker() is True


@pytest.mark.asyncio
async def test_tools_made_from_functions_share_one_class_and_still_run():
    from cognitrix.tools.tool import GenericTool, tool

    @tool(category='test')
    async def add_numbers(a: int, b: int = 2):
        """Adds two numbers."""
        return a + b

    @tool(category='test')
    async def shout(text: str):
        """Says it louder."""
        return text.upper()

    assert type(add_numbers) is GenericTool and type(shout) is GenericTool
    assert add_numbers.name == 'Add Numbers' and shout.name == 'Shout'

    assert add_numbers.validate_parameters({'a': '3'}) == {'a': 3}
    with pytest.raises(ValueError, match='Missing required parameter: a'):
        add_numbers.validate_parameters({})
    with pytest.raises(ValueError, match='Unknown parameter'):
        shout.validate_parameters({'text': 'hi', 'volume': 11})

    assert (await add_numbers.run(a=1)).content == 3
    assert (await shout.run(text='hi')).content == 'HI'
    for duplicate in (copy.deepcopy(shout), shout.model_copy(), shout.model_copy(deep=True)):
        assert (await duplicate.run(text='again')).content == 'AGAIN', 'a copied tool runs the same function'


def test_the_desktop_build_bundles_every_library_loaded_by_name():
    """PyInstaller only follows ``import`` lines; these are named in strings."""
    import ast
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spec = (root / 'desktop' / 'cognitrix-engine.spec').read_text(encoding='utf-8')
    listed = re.search(r'^LOADED_BY_NAME = (\[.*?\])$', spec, re.MULTILINE | re.DOTALL)
    collected = re.search(r'^for package in (\(.*?\)):$', spec, re.MULTILINE | re.DOTALL)
    assert listed and collected
    by_name = set(ast.literal_eval(listed.group(1)))
    whole_packages = set(ast.literal_eval(collected.group(1)))

    checked = set(warmup.ALWAYS) | set(warmup.OPTIONAL) | set(warmup.ALSO_BY_NAME)
    wanted = set(checked)
    for path in (root / 'cognitrix').rglob('*.py'):
        wanted.update(re.findall(r"\blazy_module\('([\w.]+)'\)", path.read_text(encoding='utf-8')))
    assert {'openai', 'PIL.Image', 'bs4', 'httpx2'} <= wanted
    # The packaged engine's own check (`cognitrix-engine libraries`) imports each one.
    unchecked = sorted(
        name for name in wanted if not any(known == name or known.startswith(name + '.') for known in checked)
    )
    assert not unchecked, f'add to ALSO_BY_NAME in cognitrix/common/warmup.py: {unchecked}'

    missing = sorted(
        name for name in wanted if name not in by_name and name.split('.')[0] not in whole_packages
    )
    assert not missing, f'add to LOADED_BY_NAME in desktop/cognitrix-engine.spec: {missing}'


def test_engine_reports_a_library_its_build_left_out(monkeypatch, capsys):
    from cognitrix import desktop

    assert warmup.missing_libraries() == []
    assert desktop.main(['libraries']) == 0

    monkeypatch.setattr(warmup, 'ALSO_BY_NAME', ('no_such_library_anywhere',))
    assert desktop.main(['libraries']) == 1
    assert 'no_such_library_anywhere' in capsys.readouterr().err
