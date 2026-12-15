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
    monkeypatch.setattr(warmup, '_stop', warmup.threading.Event())
    monkeypatch.setattr(warmup, '_thread', None)
    monkeypatch.setattr(warmup, '_remembering', False)
    monkeypatch.setattr(warmup, '_preloaded', set())
    monkeypatch.setattr(lazy, '_used', set())
    monkeypatch.setattr(warmup, '_used_path', lambda: tmp_path / 'warmup.json')
    monkeypatch.setattr(warmup, 'PAUSE_SECONDS', 0)
    monkeypatch.setattr(warmup, 'LIBRARIES_AFTER_SECONDS', 0)
    yield tmp_path / 'warmup.json'
    warmup.stop()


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


# --- the warm-up ends with the app, and forgets libraries nobody uses ----------

def _test_libraries(tmp_path, monkeypatch, *names):
    for name in names:
        (tmp_path / f'{name}.py').write_text('X = 1\n', encoding='utf-8')
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(warmup, 'OPTIONAL', names)


def test_a_lazy_stand_in_notes_its_first_use(fresh_warmup, tmp_path, monkeypatch):
    _test_libraries(tmp_path, monkeypatch, 'used_through_stand_in')
    stand_in = lazy.lazy_module('used_through_stand_in')
    assert 'used_through_stand_in' not in lazy.used_names()
    assert stand_in.X == 1
    assert 'used_through_stand_in' in lazy.used_names()


def test_libraries_loaded_ahead_but_never_used_are_dropped(fresh_warmup, tmp_path, monkeypatch):
    """Loading a library ahead of time is not using it: the list doesn't only ever grow."""
    import time

    _test_libraries(tmp_path, monkeypatch, 'warm_used', 'warm_unused', 'warm_needed_elsewhere')
    day = 24 * 3600
    long_ago = time.time() - 2 * day
    fresh_warmup.write_text(json.dumps({'warm_used': long_ago, 'warm_unused': long_ago}), encoding='utf-8')
    assert warmup.used_last_time() == ('warm_used', 'warm_unused')

    warmup.start(libraries=warmup.used_last_time(), remember=True)
    assert warmup.done_event().wait(10)
    assert {'warm_used', 'warm_unused'} <= set(sys.modules)
    assert lazy.lazy_module('warm_used').X == 1  # a feature used it
    import warm_needed_elsewhere  # noqa: F401 - imported by the app, not the warm-up
    warmup.stop()  # a short run is remembered on the way out

    saved = json.loads(fresh_warmup.read_text(encoding='utf-8'))
    assert saved['warm_used'] > long_ago, 'used: its time is renewed'
    assert saved['warm_unused'] == long_ago, 'only loaded ahead: its time stays'
    assert saved['warm_needed_elsewhere'] > long_ago
    # Once it has gone unused for long enough it is no longer loaded ahead.
    later = long_ago + warmup.KEEP_UNUSED_SECONDS + 1
    assert warmup.used_last_time(now=later) == ('warm_used', 'warm_needed_elsewhere')
    warmup._remember(now=later)  # noqa: SLF001
    assert 'warm_unused' not in json.loads(fresh_warmup.read_text(encoding='utf-8'))


def test_a_library_pulled_in_by_another_during_warm_up_is_not_counted_as_used(fresh_warmup, tmp_path, monkeypatch):
    _test_libraries(tmp_path, monkeypatch, 'warm_outer', 'warm_inner')
    (tmp_path / 'warm_outer.py').write_text('import warm_inner\n', encoding='utf-8')
    warmup.start(libraries=('warm_outer', 'warm_inner'), remember=False)
    assert warmup.done_event().wait(10)
    assert warmup._in_use() == set()  # noqa: SLF001


def test_stopping_ends_the_warm_up_promptly_and_it_can_start_again(fresh_warmup, monkeypatch):
    import time

    monkeypatch.setattr(warmup, 'LIBRARIES_AFTER_SECONDS', 60)
    thread = warmup.start(libraries=('json',), remember=True)
    began = time.monotonic()
    warmup.stop()
    assert not thread.is_alive() and time.monotonic() - began < 3
    assert warmup.finished(), 'nothing waits on a warm-up that has stopped'
    assert fresh_warmup.exists(), 'what was used is written down on the way out'

    monkeypatch.setattr(warmup, 'LIBRARIES_AFTER_SECONDS', 0)
    again = warmup.start(libraries=(), remember=False)
    assert again is not None and again.join(10) is None and warmup.finished()


def test_the_remember_loop_ends_when_stopped(fresh_warmup, monkeypatch):
    import time

    monkeypatch.setattr(warmup, 'REMEMBER_EVERY_SECONDS', 3600)
    thread = warmup.start(libraries=(), remember=True)
    assert warmup.done_event().wait(10)
    began = time.monotonic()
    warmup.stop()
    assert not thread.is_alive() and time.monotonic() - began < 3


def test_fastapi_works_out_included_routes_under_a_lock():
    """warmup resolves routes on its own thread while requests may do the same.
    FastAPI's _IncludedRouter builds them under its own lock (0.162); if an
    upgrade drops it, resolve the routes on the event loop instead."""
    import threading

    from fastapi import APIRouter, FastAPI
    from fastapi.routing import _IncludedRouter, iter_route_contexts

    inner = APIRouter()
    for n in range(50):
        inner.add_api_route(f'/r{n}', lambda: {'ok': True}, methods=['GET'])
    outer = APIRouter()
    outer.include_router(inner, prefix='/inner')
    app = FastAPI()
    app.include_router(outer, prefix='/api')
    included = [route for route in app.router.routes if isinstance(route, _IncludedRouter)]
    assert included and all(hasattr(route, '_effective_routes_lock') for route in included)

    results, start = [], threading.Barrier(8)

    def resolve():
        start.wait()
        results.append([id(c.original_route) for c in iter_route_contexts(app.router.routes)])

    threads = [threading.Thread(target=resolve) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(results) == 8 and all(result == results[0] for result in results)
    assert len(results[0]) >= 50


# --- a device in a group holds its scheduled runs until sync has started ------

def test_a_grouped_device_holds_runs_before_sync_has_started(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.devices import homes, identity
    from cognitrix.devices import service as service_module

    home = identity.Home(tmp_path / 'grouped')
    home.save_group({'id': 'group', 'owner': 'local'})
    svc = service_module.DeviceSync(str(tmp_path / 'sync.db'), home=home)
    monkeypatch.setattr(service_module, '_service', svc)
    task = SimpleNamespace(owner_id='local', home_device=home.identity().id)

    svc.hold_scheduling()
    assert not svc.scheduling_ready()
    assert not homes.ready(owner='local') and homes.ready(owner='someone-else')
    assert not homes.runs_here(task, None, 0.0)
    assert not homes.jobs_here(owner='local')
    # Another local account's runs don't wait for this group.
    assert homes.runs_here(SimpleNamespace(owner_id='someone-else', home_device=None), None, 0.0)


def test_a_device_on_its_own_does_not_hold_runs(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.devices import homes, identity
    from cognitrix.devices import service as service_module

    home = identity.Home(tmp_path / 'alone')
    svc = service_module.DeviceSync(str(tmp_path / 'sync.db'), home=home)
    monkeypatch.setattr(service_module, '_service', svc)
    svc.hold_scheduling()
    assert svc.scheduling_ready() and homes.ready(owner='local')
    assert homes.runs_here(SimpleNamespace(owner_id='local', home_device=None), None, 0.0)


async def test_a_device_where_sync_cannot_run_stops_holding_runs(tmp_path):
    from cognitrix.devices import identity
    from cognitrix.devices import service as service_module

    home = identity.Home(tmp_path / 'grouped')
    home.save_group({'id': 'group', 'owner': 'local'})
    svc = service_module.DeviceSync(home=home)

    def no_database():
        raise service_module.DeviceError('Device sync needs a database file.', 409)

    svc.db_path = no_database
    svc.hold_scheduling()
    assert not svc.scheduling_ready()
    await svc._start_sync()  # noqa: SLF001
    assert svc.unavailable and svc.scheduling_ready()


# --- what the app does at start and stop -------------------------------------

@pytest.fixture
def quiet_lifespan(monkeypatch):
    """The app's lifespan with every service it starts replaced by a stand-in that notes what happened."""
    import asyncio
    import contextlib
    import importlib

    from cognitrix.api import main

    events: list[str] = []
    device_started = asyncio.Event()
    never = asyncio.Event()

    async def nothing(*args, **kwargs):
        return None

    async def forever(*args, **kwargs):
        await never.wait()

    def noting(name, result=None):
        async def step(*args, **kwargs):
            events.append(name)
            return result
        return step

    def loop(name):
        def make(*args, **kwargs):
            events.append(name)
            return forever()
        return make

    class Devices:
        def hold_scheduling(self):
            events.append('hold')

        async def start(self):
            events.append('device sync starting')
            device_started.set()
            await never.wait()  # a slow start: nothing else waits for it

        async def stop(self):
            events.append('device sync stopped')

    devices = Devices()

    @contextlib.asynccontextmanager
    async def relay(app):
        yield

    class Skills:
        async def discover_all(self):
            return None

    for name, value in {
        'initialize_database': nothing, 'run_recovery_pass': nothing,
        'scheduler_loop': loop('scheduler'), 'recovery_loop': loop('recovery'),
        'start_attachment_maintenance': lambda: None, 'stop_attachment_maintenance': nothing,
        'relay_listener': relay,
    }.items():
        monkeypatch.setattr(main, name, value)
    patches = {
        'cognitrix.devices.service': {'service': lambda: devices},
        'cognitrix.hosted_apps.store': {'sleeper_loop': loop('apps'), 'move_into_apps_folder': noting('apps moved'),
                                        'backfill_icons': nothing},
        'cognitrix.knowledge': {'refresher_loop': loop('knowledge')},
        'cognitrix.meetings.notes': {'fail_interrupted': nothing},
        'cognitrix.meetings.live': {'resume_interrupted': nothing},
        'cognitrix.skills.manager': {'get_skill_manager': Skills},
        'cognitrix.swarms.service': {'recover': nothing},
        'cognitrix.arena.service': {'recover': nothing},
        'cognitrix.sessions.resume': {'recovery_loop': loop('chats'), 'shutting_down': lambda: None},
        'cognitrix.usage.harness_limits': {'waiting_loop': loop('held')},
        'cognitrix.agents.templates': {'upgrade_default_assistants': noting('prompts'),
                                       'grant_default_tools': noting('tools')},
        'cognitrix.agents.all_tools': {'upgrade_main_assistants': noting('every tool')},
        'cognitrix.computer.paired.store': {'forget_old_pcs': nothing},
        'cognitrix.computer.paired.connector': {'forget_old_link': lambda: None},
        'cognitrix.channels.service': {'start_channels': noting('channels'), 'stop_channels': nothing},
        'cognitrix.agent_email.service': {'start_email': noting('email'), 'stop_email': nothing},
        'cognitrix.tailscale.service': {'start': noting('tailscale'), 'stop': nothing},
        'cognitrix.celery_worker': {'stop_worker_when_idle_loop': loop('worker rest')},
        'cognitrix.common.warmup': {'start': lambda *a, **k: events.append('warm-up'),
                                    'stop': lambda *a, **k: events.append('warm-up stopped')},
        'cognitrix.common.quiet': {'start': lambda *a, **k: events.append('quiet'),
                                   'stop': lambda *a, **k: events.append('quiet stopped')},
    }
    for module_name, values in patches.items():
        module = importlib.import_module(module_name)
        for name, value in values.items():
            monkeypatch.setattr(module, name, value)
    from cognitrix.computer.paired.hub import hub
    monkeypatch.setattr(hub, 'serving', hub.serving)
    return main, events, device_started


async def test_the_app_holds_runs_before_its_scheduler_first_looks(quiet_lifespan):
    import asyncio

    main, events, device_started = quiet_lifespan
    async with main.lifespan(main.app):
        await asyncio.wait_for(device_started.wait(), 5)
        for _ in range(50):
            if {'channels', 'email', 'tailscale', 'every tool', 'apps moved'} <= set(events):
                break
            await asyncio.sleep(0.01)
        assert events.index('hold') < events.index('scheduler')
        # A device sync that is still starting holds up none of the others.
        assert {'channels', 'email', 'tailscale', 'apps moved'} <= set(events)
        assert events.index('prompts') < events.index('tools') < events.index('every tool')
        assert 'device sync stopped' not in events
    assert 'device sync stopped' in events
    assert 'warm-up stopped' in events and 'quiet stopped' in events


# --- default assistants are brought up to date without losing edits ----------

@pytest.fixture
async def agents_db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'agents.db'))
    await _ensure_schema()
    yield
    await DBMS.disconnect_async()


async def test_updating_default_prompts_keeps_edits_made_meanwhile(agents_db, monkeypatch):
    from cognitrix.agents import templates
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM

    old = templates._EARLIER_DEFAULT_PROMPTS[0].replace('{user_name}', 'Ada')  # noqa: SLF001
    await Agent(name='Assistant', llm=LLM(provider='ollama'), system_prompt=old, owner_id='u1').save()
    await Agent(name='Other', llm=LLM(provider='ollama'), system_prompt=old, owner_id='u1').save()
    snapshot = await Agent.all()

    # While the update runs (after start, with the app answering) the person edits both.
    renamed = next(a for a in await Agent.all() if a.name == 'Assistant')
    await Agent.update_one({'id': renamed.id}, {'name': 'Renamed', 'description': 'mine'})
    rewritten = next(a for a in await Agent.all() if a.name == 'Other')
    await Agent.update_one({'id': rewritten.id}, {'system_prompt': 'my own words'})

    async def stale_all(*args, **kwargs):
        return snapshot

    monkeypatch.setattr(Agent, 'all', stale_all)
    assert await templates.upgrade_default_assistants() == 1
    monkeypatch.undo()

    renamed = await Agent.get(renamed.id)
    assert renamed.name == 'Renamed' and renamed.description == 'mine', 'other fields are not written back'
    assert renamed.system_prompt == templates.default_assistant_prompt('Ada')
    assert (await Agent.get(rewritten.id)).system_prompt == 'my own words', 'a prompt they changed is theirs'


# --- small things -------------------------------------------------------------

def test_a_tool_result_does_not_import_or_use_pillow_to_check_for_an_image(monkeypatch):
    from cognitrix.tools.utils import ToolCallResult, ToolResultType

    monkeypatch.setitem(sys.modules, 'PIL.Image', None)  # blocked: counts as not loaded
    assert ToolCallResult(tool_name='t', content='hello').type == ToolResultType.TEXT

    class FakeImage:
        pass

    monkeypatch.setitem(sys.modules, 'PIL.Image', type(sys)('PIL.Image'))
    sys.modules['PIL.Image'].Image = FakeImage
    monkeypatch.setattr(lazy, '_used', set())
    assert ToolCallResult(tool_name='t', content=FakeImage()).type == ToolResultType.IMAGE
    assert 'PIL.Image' not in lazy.used_names(), 'a check is not a use'


def test_the_desktop_smoke_test_gives_up_on_a_hung_engine(monkeypatch, tmp_path, capsys):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / 'desktop' / 'scripts' / 'smoke_engine.py'
    spec = importlib.util.spec_from_file_location('smoke_engine_for_test', path)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    seen = {}

    def hung(command, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(command, kwargs.get('timeout'), output=b'partial', stderr=None)

    monkeypatch.setattr(smoke.subprocess, 'run', hung)
    monkeypatch.setattr(sys, 'argv', ['smoke_engine.py', '--timeout', '7'])
    assert smoke.main() == 1
    assert seen['timeout'] == 7
    assert 'did not list its libraries within 7 seconds' in capsys.readouterr().err
