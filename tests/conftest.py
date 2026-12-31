"""Test configuration and shared fixtures for Cognitrix tests."""

import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cognitrix import app_settings as _app_settings

# Settings saved from the app live in a throwaway file during tests, and a
# value a test sets with monkeypatch.setenv still counts when nothing is
# saved (the app itself never reads these from the environment).
_APP_SETTINGS_DIR = Path(tempfile.mkdtemp(prefix='cognitrix-app-settings-'))
_app_settings.settings_file = lambda: _APP_SETTINGS_DIR / 'app_settings.json'
_app_settings._env_fallback = True

# Keys (sign-ins, saved secrets) live in a throwaway folder too, never the
# real home folder, and the one-time copy from environment variables is
# already done there.
from cognitrix.common import secret_box as _secret_box  # noqa: E402

_KEYS_DIR = Path(tempfile.mkdtemp(prefix='cognitrix-keys-'))
_secret_box._key_file = lambda: _KEYS_DIR / 'secrets.key'
(_KEYS_DIR / '.keys-adopted').write_text('test')


# This device's sync identity and group (cognitrix/devices) too.
import os as _os  # noqa: E402

_os.environ['COGNITRIX_DEVICES_DIR'] = tempfile.mkdtemp(prefix='cognitrix-devices-')

# Tailscale's files (door ports, last known addresses) too.
from cognitrix import tailscale as _tailscale  # noqa: E402

_TAILSCALE_DIR = Path(tempfile.mkdtemp(prefix='cognitrix-tailscale-'))
_tailscale.folder = lambda: _TAILSCALE_DIR

# Latency records (common/timing_log.py) too.
from cognitrix.common import timing_log as _timing_log  # noqa: E402

_TIMING_DIR = Path(tempfile.mkdtemp(prefix='cognitrix-timing-'))
_timing_log.folder = lambda: _TIMING_DIR

# Providers' saved model lists too (providers/live_models.py).
from cognitrix.providers import live_models as _live_models  # noqa: E402

_MODEL_LISTS_DIR = Path(tempfile.mkdtemp(prefix='cognitrix-model-lists-'))
_live_models._cache_dir = lambda: _MODEL_LISTS_DIR


# The tests open SQLite files. With COGNITRIX_TEST_DATABASE_URL set (for
# example postgresql://user:password@localhost:5432/cognitrix_test) each of
# those opens that server database instead, emptied first, so the same tests
# check PostgreSQL, MySQL or MongoDB. Tests that read the SQLite file itself
# are skipped there (see ``sqlite_only``).
_SERVER_DATABASE_URL = _os.environ.get('COGNITRIX_TEST_DATABASE_URL', '')


def pytest_configure(config):
    config.addinivalue_line('markers', 'sqlite_only: reads the SQLite file directly; skipped on a server database')
    config.addinivalue_line(
        'markers',
        'relational: needs SQL or a feature that refuses MongoDB (task runs); skipped on MongoDB',
    )


def pytest_collection_modifyitems(config, items):
    if not _SERVER_DATABASE_URL:
        return
    skip = pytest.mark.skip(reason='reads the SQLite file directly')
    relational = pytest.mark.skip(reason='needs a relational database')
    mongodb = _SERVER_DATABASE_URL.startswith('mongodb')
    for item in items:
        if item.get_closest_marker('sqlite_only'):
            item.add_marker(skip)
        elif mongodb and item.get_closest_marker('relational'):
            item.add_marker(relational)


if _SERVER_DATABASE_URL:
    @pytest.fixture(autouse=True)
    async def _server_database(monkeypatch):
        from urllib.parse import unquote, urlsplit

        from odbms import DBMS

        url = urlsplit(_SERVER_DATABASE_URL)
        where = {
            'host': url.hostname or 'localhost',
            'port': url.port,
            'username': unquote(url.username) if url.username else None,
            'password': unquote(url.password) if url.password else None,
            'database': url.path.lstrip('/') or 'cognitrix_test',
        }
        if url.scheme == 'mongodb' and url.query:
            from urllib.parse import parse_qsl

            where['options'] = {key: {'true': True, 'false': False}.get(value, value)
                                for key, value in parse_qsl(url.query)}
        real = DBMS.initialize_async
        opened: set[str] = set()
        servers: list = []

        async def initialize_async(dbms, *args, **kwargs):
            if dbms != 'sqlite':
                return await real(dbms, *args, **kwargs)
            await real(url.scheme, **where)
            servers.append(DBMS.Database)
            name = str(kwargs.get('database') or (args[4] if len(args) > 4 else ''))
            if name not in opened:  # a second open of the same file is a restart: keep its rows
                opened.add(name)
                for table in await DBMS.Database.tables():
                    await DBMS.Database.drop_table(table)

        monkeypatch.setattr(DBMS, 'initialize_async', initialize_async)
        yield
        for server in servers:  # a test may have put a stand-in in DBMS.Database since
            await server.disconnect()


@pytest.fixture(autouse=True)
def _tailscale_per_test():
    """No Tailscale addresses or remembered ports leak between tests."""
    from cognitrix.common import addresses

    for path in _TAILSCALE_DIR.glob('*'):
        if path.is_file():
            path.unlink()
    addresses._cache = None
    yield


@pytest.fixture(autouse=True)
def _locks_per_test(monkeypatch):
    """Each test runs in its own event loop, and a lock that tasks once waited
    on belongs to the loop it was in. The app has one loop per process."""
    import asyncio
    import importlib

    for module, name in (
        ('cognitrix.usage', '_lock'),
        ('cognitrix.usage.pricing', '_lock'),
        ('cognitrix.public_agents.service', '_DAY_LOCK'),
        ('cognitrix.api.routes.auth', '_INVITE_CLAIMS'),
        ('cognitrix.payments.service', '_card_lock'),
    ):
        monkeypatch.setattr(importlib.import_module(module), name, asyncio.Lock())
    yield


@pytest.fixture
def mock_llm_response():
    """Create a mock LLM response."""
    response = MagicMock()
    response.llm_response = "Test response"
    return response


@pytest.fixture
def mock_embedding():
    """Create a mock embedding vector."""
    return [0.1, 0.2, 0.3, 0.4, 0.5]


@pytest.fixture(autouse=True)
def _app_settings_per_test(monkeypatch):
    """Process-only overrides (command line flags, the desktop's sign-in
    length) and saved values don't leak from one test into the next."""
    monkeypatch.setattr(_app_settings, '_overrides', {})
    path = _app_settings.settings_file()
    if path.exists():
        path.unlink()
    _app_settings._cache = None
    yield


@pytest.fixture(autouse=True)
def _settings_methods_per_test():
    """Keep instance-level method patches on ``settings`` from shadowing later
    class-level ``type(settings)`` patches under pytest <= 9.1.1 (pre-#10644)."""
    from cognitrix.config import settings

    def _clear_shadowed_methods() -> None:
        for name in list(settings.__dict__):
            if callable(getattr(type(settings), name, None)):
                settings.__dict__.pop(name, None)

    _clear_shadowed_methods()
    yield
    _clear_shadowed_methods()


@pytest.fixture(autouse=True)
def _main_assistant_setup_per_test(monkeypatch, tmp_path):
    """Which people had their main assistant marked once is per test."""
    from cognitrix.agents import all_tools

    monkeypatch.setattr(all_tools, '_once_path', lambda: tmp_path / 'main_assistant_setup.json')
    yield


@pytest.fixture(autouse=True)
def _secrets_key(monkeypatch):
    """Encrypt saved secrets with a test key, not a file in the real home folder."""
    from cognitrix.common import secret_box

    secret_box._key_file().write_text('test-secrets-key')
    secret_box._old_keys_file().unlink(missing_ok=True)
    secret_box.reset_key_cache()
    yield
    secret_box.reset_key_cache()


@pytest.fixture(autouse=True)
def _no_default_sandbox(monkeypatch, tmp_path):
    """The agents' sandboxed computer is on by default wherever Docker is
    installed; tests start with it off and no saved setting, unless they
    switch it on themselves."""
    from cognitrix.computer.sandbox import client as sandbox_client

    monkeypatch.setattr(sandbox_client, '_docker_installed', lambda: False)
    monkeypatch.setattr(sandbox_client, 'SETTINGS_FILE', tmp_path / 'computer-sandbox.json')
    yield


@pytest.fixture(autouse=True)
def _no_cli_limit_checks(monkeypatch):
    """A coding agent CLI turn reads the CLI's plan limits afterwards; tests
    that fake a CLI must not start that extra run (usage/harness_limits.py)."""
    from cognitrix.usage import harness_limits

    monkeypatch.setattr(harness_limits, 'AUTO_REFRESH', False)
    yield


@pytest.fixture(autouse=True)
def _no_memory_embeddings(monkeypatch):
    """Memory search by meaning loads an 80 MB model on first use; tests that
    want it install a fake embedder with cognitrix.memory.semantic.set_embedder."""
    monkeypatch.setenv('COGNITRIX_MEMORY_EMBEDDINGS', '0')
    yield
    from cognitrix.memory import semantic

    semantic.set_embedder(None)


@pytest.fixture(autouse=True)
def _reset_execution_context_per_test():
    """Keep leaked ToolExecutionContext / harness.turn state from poisoning later tests."""
    from cognitrix.providers import harness
    from cognitrix.tools import utils as tool_utils

    tool_utils.set_execution_context(tool_utils._DEFAULT_EXECUTION_CONTEXT)
    harness.turn.set(None)
    tool_utils.invalidate_host_cli_policy_cache()
    try:
        yield
    finally:
        harness.turn.set(None)
        tool_utils.set_execution_context(tool_utils._DEFAULT_EXECUTION_CONTEXT)
        tool_utils.invalidate_host_cli_policy_cache()


@pytest.fixture(autouse=True)
def _no_worker_model_routes(monkeypatch):
    """Swarm workers pick models from the providers that have keys
    (providers/catalog.py). The keys of whoever runs the tests must not
    change what a test's workers run on: no provider counts as usable
    unless a test says so."""
    from cognitrix.providers import catalog
    from cognitrix.swarms import service

    monkeypatch.setattr(catalog, '_usable', lambda provider, model='': False)
    # Workers that share a prompt start together (tests of the stagger set it).
    monkeypatch.setattr(service, 'WARM_SECONDS', 0.0)
