"""Settings > Health: real checks of what is set up, kept per person."""
from types import SimpleNamespace

import pytest

from cognitrix import health
from cognitrix.utils.llm_response import LLMResponse

USER = SimpleNamespace(id='u1', email='me@example.com')


@pytest.fixture(autouse=True)
def _files(tmp_path, monkeypatch):
    monkeypatch.setattr(health, '_file', lambda key: tmp_path / f'{key}.json')


def _only(monkeypatch, checks):
    async def fake(user):
        return checks
    monkeypatch.setattr(health, 'checks_for', fake)


async def _pass():
    return health.ok('fine')


async def _fail():
    return health.failed('The key was refused.', 'Paste a new one.', '/settings/models')


async def _boom():
    raise RuntimeError('kaput')


@pytest.mark.asyncio
async def test_run_keeps_results_and_skips_full_checks(monkeypatch):
    sent = []

    async def send():
        sent.append(1)
        return health.ok('sent')

    _only(monkeypatch, [
        health.Check('a', 'Models', 'OpenAI', _pass),
        health.Check('b', 'Models', 'Anthropic', _fail),
        health.Check('c', 'This server', 'Database', _boom),
        health.Check('d', 'This server', 'Send me a test email', send, full=True),
    ])
    got = await health.run(USER)
    assert (got['passed'], got['failed']) == (1, 2) and not sent
    by_id = {row['id']: row['result'] for row in got['checks']}
    assert by_id['b']['fix'] == 'Paste a new one.' and by_id['b']['link'] == '/settings/models'
    assert 'kaput' in by_id['c']['detail'] and by_id['d'] is None

    one = await health.run(USER, 'd')
    assert sent == [1] and {r['id']: r['result'] and r['result']['status'] for r in one['checks']}['d'] == 'pass'
    assert (await health.get_status(USER))['failed'] == 2, 'results are kept between visits'


@pytest.mark.asyncio
async def test_model_check_explains_the_failure(monkeypatch):
    from cognitrix.providers.base import LLMManager

    async def generate(llm, prompt, stream=False, tools=None, **kw):
        return LLMResponse(error='Error code: 429 - insufficient_quota')

    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test')
    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(generate))
    result = await health._model('openai')
    assert result.status == health.FAIL and 'out of credit' in result.fix

    async def fine(llm, prompt, stream=False, tools=None, **kw):
        return LLMResponse()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fine))
    assert (await health._model('openai')).status == health.PASS


@pytest.mark.asyncio
async def test_checks_list_never_raises_without_a_database(monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p == 'anthropic')
    checks = await health.checks_for(USER)
    ids = [c.id for c in checks]
    assert 'model:anthropic' in ids and 'database' in ids and 'worker' in ids


@pytest.mark.asyncio
async def test_nightly_tells_once_when_something_breaks(monkeypatch, tmp_path):
    from cognitrix.config import settings
    from cognitrix.models import user as user_model
    from cognitrix.tasks import automation

    monkeypatch.setattr(type(settings), 'workdir', property(lambda self: tmp_path), raising=False)
    monkeypatch.setattr(health, '_file', lambda key: tmp_path / 'health' / 'x.json')
    state = {'ok': True}

    async def flaky():
        return health.ok() if state['ok'] else health.failed('down')

    _only(monkeypatch, [health.Check('a', 'Models', 'OpenAI', flaky)])

    async def get(_id):
        return USER
    monkeypatch.setattr(user_model.User, 'get', staticmethod(get))
    alerts = []

    async def notify(user_id, title, message, **kw):
        alerts.append(message)
    monkeypatch.setattr(automation, 'create_notification', notify)

    health.set_nightly(USER, True)
    await health.run(USER)
    from datetime import UTC, datetime

    state['ok'] = False
    health._last_tick = float('-inf')
    assert await health.nightly_tick(datetime(2030, 1, 2, 3, 0, tzinfo=UTC)) == 1
    assert alerts and 'OpenAI' in alerts[0]
    health._last_tick = float('-inf')
    assert await health.nightly_tick(datetime(2030, 1, 2, 5, 0, tzinfo=UTC)) == 0, 'once a day'
    health._last_tick = float('-inf')
    await health.nightly_tick(datetime(2030, 1, 3, 3, 0, tzinfo=UTC))
    assert len(alerts) == 1, 'still failing is not news'


@pytest.mark.asyncio
async def test_cli_health_check_strips_pyinstaller_env_when_frozen(monkeypatch):
    import subprocess
    import sys

    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/cognitrix-engine/_internal')
    monkeypatch.delenv('LD_LIBRARY_PATH_ORIG', raising=False)
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)

    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured['argv'] = argv
        captured['env'] = kwargs.get('env')
        return subprocess.CompletedProcess(argv, 0, stdout='codex-cli 0.177.1\n', stderr='')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    from cognitrix.providers import harness

    monkeypatch.setattr(harness, 'get_harness', lambda _k: None)

    result = await health._cli('codex', '/usr/bin/codex')
    assert result.status == health.PASS
    assert captured['argv'] == ['/usr/bin/codex', '--version']
    assert captured['env'] is not None
    assert 'LD_LIBRARY_PATH' not in captured['env']
    assert '_PYI_LINUX_PROCESS_NAME' not in captured['env']
