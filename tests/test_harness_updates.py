"""Coding agent CLI versions and updates (cognitrix/providers/harness_updates.py)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
from cognitrix.providers import harness
from cognitrix.providers import harness_updates as hu


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    hu._latest.clear()
    hu._jobs.clear()
    hu._queue.clear()
    hu._probes.clear()
    monkeypatch.setattr(hu, '_which', lambda name: f'/usr/bin/{name}')
    yield


def test_parse_and_compare_versions():
    assert hu.parse_version('2.1.335 (Claude Code)') == '2.1.335'
    assert hu.parse_version('codex-cli 0.173.0') == '0.173.0'
    assert hu.parse_version('v1.5.23') == '1.5.23'
    assert hu.parse_version('nothing here') is None
    assert hu.is_behind('2.1.9', '2.1.10')
    assert not hu.is_behind('2.1.10', '2.1.10')
    assert not hu.is_behind('2.2.0', '2.1.10')
    assert not hu.is_behind(None, '1.0.0')


def _npm_tree(tmp_path: Path, package: str, *, windows_shim: bool = False) -> Path:
    if windows_shim:
        prefix = tmp_path / 'AppData' / 'Roaming' / 'npm'
        (prefix / 'node_modules' / Path(*package.split('/'))).mkdir(parents=True)
        (prefix / 'node_modules' / Path(*package.split('/')) / 'package.json').write_text('{}')
        shim = prefix / 'claude.cmd'
        shim.write_text('@echo off')
        return shim
    real = tmp_path / 'lib' / 'node_modules' / Path(*package.split('/')) / 'cli.js'
    real.parent.mkdir(parents=True)
    real.write_text('')
    (tmp_path / 'bin').mkdir()
    link = tmp_path / 'bin' / 'claude'
    link.symlink_to(real)
    return link


@pytest.mark.skipif(sys.platform == 'win32', reason='symlinks')
def test_detect_npm_global_uses_its_prefix(tmp_path):
    link = _npm_tree(tmp_path, '@anthropic-ai/claude-code')
    got = hu.detect('claude-code', str(link), '2.1.0')
    assert got.method == 'npm'
    assert got.command == ['/usr/bin/npm', 'install', '-g', '--prefix', str(tmp_path),
                           '@anthropic-ai/claude-code@latest']
    assert got.latest_from == 'npm'


def test_detect_windows_npm_shim(tmp_path):
    shim = _npm_tree(tmp_path, '@anthropic-ai/claude-code', windows_shim=True)
    got = hu.detect('claude-code', str(shim))
    assert got.method == 'npm'
    assert got.command[3:5] == ['--prefix', str(shim.parent)]


@pytest.mark.parametrize(('key', 'path', 'method', 'command'), [
    ('claude-code', '/home/a/.local/share/claude/versions/2.1.3', 'native', ['update']),
    ('claude-code', 'C:/Users/a/.local/bin/claude.exe', 'native', ['update']),
    ('opencode', '/home/a/.opencode/bin/opencode', 'native', ['upgrade', '--method', 'curl']),
    ('copilot-cli', '/home/a/.bun/bin/copilot', 'bun', ['add', '-g', '@github/copilot@latest']),
    ('copilot-cli', '/home/a/.local/share/pnpm/copilot', 'pnpm', ['add', '-g', '@github/copilot@latest']),
    ('codex', '/opt/homebrew/Cellar/codex/0.170.0/bin/codex', 'brew', ['upgrade', 'codex']),
    ('claude-code', '/opt/homebrew/Caskroom/claude-code/2.1.0/claude', 'brew', ['upgrade', '--cask', 'claude-code']),
])
def test_detect_installers(key, path, method, command):
    got = hu.detect(key, path)
    assert got.method == method
    assert got.command[1:] == command


def test_detect_codex_standalone_sets_codex_home():
    got = hu.detect('codex', '/home/a/.codex/packages/standalone/bin/codex')
    assert got.method == 'native' and got.command[1:] == ['update']
    assert got.env == {'CODEX_HOME': '/home/a/.codex'}
    assert got.latest_from == 'codex'


@pytest.mark.parametrize(('path', 'method'), [
    ('/nix/store/abc-claude/bin/claude', 'nix'),
    ('C:/Users/a/AppData/Local/Microsoft/WinGet/Links/claude.exe', 'winget'),
    ('C:/ProgramData/chocolatey/bin/claude.exe', 'choco'),
    ('C:/Users/a/scoop/shims/claude.exe', 'scoop'),
    ('/home/a/.local/share/mise/installs/claude/2.1/bin/claude', 'mise'),
    ('/somewhere/odd/claude', 'unknown'),
])
def test_detect_manual_only(path, method):
    got = hu.detect('claude-code', path)
    assert got.method == method
    assert got.command is None
    assert got.manual


def test_opencode_2_stays_on_its_own_package():
    assert hu.detect('opencode', '/x/.bun/bin/opencode', '2.4.4').package == '@opencode/cli'
    assert hu.detect('opencode', '/x/.bun/bin/opencode', '1.19.6').package == 'opencode-ai'


def test_antigravity_updates_by_download_unless_a_package_manager_owns_it():
    assert hu.detect('antigravity-cli', '/home/a/.local/bin/agy').method == 'agy'
    assert hu.detect('antigravity-cli', 'C:/ProgramData/chocolatey/bin/agy.exe').command is None


def test_latest_version_sources_and_cache(monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        host = urlparse(url).hostname
        if host == 'registry.npmjs.org':
            return json.dumps({'version': '0.173.0'}).encode()
        if host == 'downloads.claude.ai':
            return b'2.1.335\n'
        if host == 'releases.openai.com':
            return json.dumps({'tag_name': 'rust-v0.172.0'}).encode()
        return json.dumps({'version': '1.5.23'}).encode()

    monkeypatch.setattr(hu, '_fetch', fetch)
    assert hu.latest_version('npm', '@openai/codex') == '0.173.0'
    assert hu.latest_version('npm', '@openai/codex') == '0.173.0'
    assert len(calls) == 1  # kept an hour
    assert hu.latest_version('claude') == '2.1.335'
    assert hu.latest_version('codex') == '0.172.0'
    assert hu.latest_version('agy') == '1.5.23'
    assert hu.latest_version('') is None


def test_failed_lookup_is_retried_soon(monkeypatch):
    def broken(url):
        raise OSError('offline')

    monkeypatch.setattr(hu, '_fetch', broken)
    assert hu.latest_version('npm', 'x') is None
    value, expires = hu._latest['npm:x']
    assert value is None and expires - time.time() <= hu.LATEST_FAILED_TTL + 1


def _wait(key):
    for _ in range(200):
        job = hu.get_job(key)
        if job and job.status not in ('queued', 'running'):
            return job
        time.sleep(0.02)
    raise AssertionError('update never finished')


def test_update_runs_the_installers_command(monkeypatch):
    versions = iter(['2.1.0', '2.1.335'])
    ran = []
    monkeypatch.setattr(harness, 'find_program', lambda key: '/home/a/.local/share/claude/versions/2.1.0')
    monkeypatch.setattr(hu, 'installed_version', lambda program: next(versions))
    monkeypatch.setattr(hu, '_run', lambda argv, timeout, env=None: (ran.append(argv), (0, 'Updated'))[1])
    hu.start_update('claude-code')
    job = _wait('claude-code')
    assert ran == [['/home/a/.local/share/claude/versions/2.1.0', 'update']]
    assert job.status == 'updated'
    assert (job.from_version, job.to_version) == ('2.1.0', '2.1.335')
    assert job.output == 'Updated'


def test_update_reports_failure_and_unchanged(monkeypatch):
    monkeypatch.setattr(harness, 'find_program', lambda key: '/home/a/.bun/bin/copilot')
    monkeypatch.setattr(hu, 'installed_version', lambda program: '0.70.0')
    monkeypatch.setattr(hu, '_run', lambda argv, timeout, env=None: (1, 'EACCES'))
    hu.start_update('copilot-cli')
    job = _wait('copilot-cli')
    assert job.status == 'failed' and 'code 1' in job.message and job.output == 'EACCES'

    monkeypatch.setattr(hu, '_run', lambda argv, timeout, env=None: (0, 'up to date'))
    hu.start_update('copilot-cli')
    assert _wait('copilot-cli').status == 'unchanged'


def test_update_refused_while_the_cli_is_working(monkeypatch):
    monkeypatch.setattr(harness, 'find_program', lambda key: '/home/a/.bun/bin/copilot')
    monkeypatch.setattr(harness, 'running_count', lambda program: 2)
    with pytest.raises(hu.UpdateRefused) as refused:
        hu.start_update('copilot-cli')
    assert refused.value.busy and '2 chats' in refused.value.message
    monkeypatch.setattr(hu, 'installed_version', lambda program: '0.70.0')
    monkeypatch.setattr(hu, '_run', lambda argv, timeout, env=None: (0, ''))
    hu.start_update('copilot-cli', force=True)
    assert _wait('copilot-cli').status == 'unchanged'


def test_update_refused_for_missing_or_manual_installs(monkeypatch):
    monkeypatch.setattr(harness, 'find_program', lambda key: None)
    with pytest.raises(hu.UpdateRefused):
        hu.start_update('codex')
    with pytest.raises(hu.UpdateRefused):
        hu.start_update('not-a-cli')
    monkeypatch.setattr(harness, 'find_program', lambda key: '/nix/store/x/bin/codex')
    monkeypatch.setattr(hu, 'installed_version', lambda program: '0.1.0')
    hu.start_update('codex')
    assert _wait('codex').status == 'failed'


def test_agy_download_checks_host_and_checksum(monkeypatch, tmp_path):
    binary = b'\x7fELF new agy'
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w:gz') as archive:
        info = tarfile.TarInfo('antigravity')
        info.size = len(binary)
        archive.addfile(info, io.BytesIO(binary))
    payload = data.getvalue()
    target = tmp_path / 'agy'
    target.write_bytes(b'old')
    url = 'https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.23/linux-x64/cli.tar.gz'
    manifest = {'version': '1.5.23', 'url': url, 'sha512': hashlib.sha512(payload).hexdigest()}
    monkeypatch.setattr(hu, 'agy_manifest', lambda: manifest)

    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(hu.urllib.request, 'urlopen', lambda request, timeout=0: Answer(payload))
    assert '1.5.23' in hu._download_agy(str(target))
    assert target.read_bytes() == binary
    assert os.access(target, os.X_OK) or sys.platform == 'win32'

    manifest['sha512'] = '0' * 128
    target.write_bytes(b'old')
    with pytest.raises(RuntimeError, match='checksum'):
        hu._download_agy(str(target))
    assert target.read_bytes() == b'old'

    manifest.update(url='https://evil.example/agy.tar.gz', sha512=hashlib.sha512(payload).hexdigest())
    with pytest.raises(RuntimeError, match='manifest'):
        hu._download_agy(str(target))


def test_status_lists_every_cli(monkeypatch):
    monkeypatch.setattr(harness, 'find_program', lambda key: '/home/a/.bun/bin/x' if key == 'copilot-cli' else None)
    monkeypatch.setattr(hu, 'installed_version', lambda program: '0.70.0')
    monkeypatch.setattr(hu, 'latest_version', lambda source, package='', fresh=False: '0.72.0' if source else None)
    view = {c['key']: c for c in hu.status()['clis']}
    assert set(view) == set(harness.HARNESSES)
    copilot = view['copilot-cli']
    assert copilot['installed'] and copilot['version'] == '0.70.0' and copilot['update_available']
    assert copilot['method'] == 'bun' and copilot['can_update']
    assert 'gemini-cli' not in view
    assert not view['codex']['installed'] and not view['codex']['update_available']


def test_sandbox_versions_parse():
    text = 'claude\t2.1.300 (Claude Code)\ncodex\tcodex-cli 0.170.0\nagy\t\nnope\t1.0.0\n'
    assert hu.parse_sandbox_versions(text) == {'claude-code': '2.1.300', 'codex': '0.170.0', 'antigravity-cli': None}


def test_sandbox_versions_never_start_the_computer(monkeypatch):
    from cognitrix.computer.sandbox import client

    mgr = SimpleNamespace(existing=lambda owner: None)
    monkeypatch.setattr(client, 'sandbox_mode', lambda: 'docker')
    monkeypatch.setattr(client, 'get_manager', lambda: mgr)
    assert hu.sandbox_versions('u1') == {'enabled': True, 'running': False, 'clis': []}

    mgr.existing = lambda owner: 'box'
    mgr.exec_script = lambda box, script, timeout=0: (0, 'claude\t2.1.0\n', '')
    mgr.update_available = lambda box: True
    monkeypatch.setattr(hu, 'latest_version', lambda source, package='', fresh=False: '2.1.335')
    got = hu.sandbox_versions('u1')
    assert got['image_update'] is True
    assert got['clis'] == [{'key': 'claude-code', 'label': 'Claude Code', 'version': '2.1.0',
                            'latest': '2.1.335', 'update_available': True}]


def _client(monkeypatch, desktop: bool = True):
    from cognitrix.api.routes import system

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1' if desktop else '0')
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '1' if desktop else '0')
    app = FastAPI()
    app.include_router(system.system_api)
    ctx = AuthContext(user=SimpleNamespace(id='u1', name='Amos'))
    app.dependency_overrides[jwt_only] = lambda: ctx
    app.dependency_overrides[get_auth_context] = lambda: ctx
    return TestClient(app)


def test_routes(monkeypatch):
    monkeypatch.setattr(hu, 'status', lambda fresh=False: {'clis': [], 'checked_at': 1.0, 'fresh': fresh})
    client = _client(monkeypatch)
    assert client.get('/system/coding-clis?refresh=true').json()['fresh'] is True

    def refuse(key, force=False):
        raise hu.UpdateRefused('busy now', busy=True)

    monkeypatch.setattr(hu, 'start_update', refuse)
    answer = client.post('/system/coding-clis/codex/update', json={})
    assert answer.status_code == 409 and answer.json()['detail'] == {'message': 'busy now', 'busy': True}

    monkeypatch.setattr(hu, 'start_update', lambda key, force=False: hu.Job(key, status='queued'))
    assert client.post('/system/coding-clis/codex/update', json={'force': True}).json()['job']['status'] == 'queued'


def test_routes_refused_on_a_shared_server(monkeypatch):
    client = _client(monkeypatch, desktop=False)
    assert client.get('/system/coding-clis').status_code == 403
    assert client.post('/system/coding-clis/codex/update').status_code == 403


def test_running_count_tracks_live_cli_runs(tmp_path):
    proc = SimpleNamespace(poll=lambda: None)
    done = SimpleNamespace(poll=lambda: 0)
    program = str(tmp_path / 'claude')
    key = os.path.normcase(os.path.realpath(program))
    harness._live[:] = [(key, proc), (key, done)]
    try:
        assert harness.running_count(program) == 1
        assert harness.running_count(None) == 0
    finally:
        harness._live.clear()


def test_queued_update_rechecks_busy_before_running(monkeypatch):
    monkeypatch.setattr(harness, 'find_program', lambda key: '/home/a/.bun/bin/copilot')
    monkeypatch.setattr(hu, 'installed_version', lambda program: '0.70.0')
    ran = []
    monkeypatch.setattr(hu, '_run', lambda argv, timeout, env=None: (ran.append(argv), (0, ''))[1])
    job = hu.Job('copilot-cli')
    monkeypatch.setattr(harness, 'running_count', lambda program: 1)
    hu._run_job(job)
    assert job.status == 'failed' and 'left alone' in job.message and ran == []
    forced = hu.Job('copilot-cli', force=True)
    hu._run_job(forced)
    assert forced.status == 'unchanged' and ran


def test_finished_cli_runs_leave_the_live_registry():
    import asyncio

    async def go():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        harness._spawn([sys.executable, '-c', 'print(1)'], '', '.', {}, loop, queue)
        while await queue.get() is not None:
            pass

    harness._live.clear()
    asyncio.run(go())
    assert harness._live == []
