"""Generic local & ACP Registry harness provider and API routes."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cognitrix import app_settings
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
from cognitrix.config import settings
from cognitrix.providers import acp_registry as ar


@pytest.fixture(autouse=True)
def _isolated_store(monkeypatch, tmp_path):
    """Isolate app_settings.json, registry cache, and PATH lookups per test."""
    monkeypatch.setattr(app_settings, 'settings_file', lambda: tmp_path / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(settings, 'workdir', tmp_path)
    ar.reset_registry_cache()
    yield
    ar.reset_registry_cache()


# --- ID & provider key helpers ----------------------------------------------------

@pytest.mark.parametrize(('value', 'expected_id'), [
    ('acp:kiro', 'kiro'),
    ('ACP:Kiro_CLI-1', 'kiro_cli-1'),
    ('  acp:a  ', 'a'),
    ('acp:' + 'a' * 64, 'a' * 64),
    ('acp:' + 'a' * 65, ''),
    ('acp:', ''),
    ('acp:-bad', ''),
    ('acp:_bad', ''),
    ('acp:bad/path', ''),
    ('acp:bad..dots', ''),
    ('acp:bad:colon', ''),
    ('kiro', ''),
    ('claude-code', ''),
    ('', ''),
    (None, ''),
])
def test_provider_prefix_and_id_parsing(value, expected_id):
    assert ar.custom_acp_id(value) == expected_id
    assert ar.is_custom_acp_provider(value) is bool(expected_id)


# --- Strict input validation ------------------------------------------------------

@pytest.mark.parametrize('bad_cmd', [
    '',
    '   ',
    'kiro; rm -rf /',
    'kiro && whoami',
    'kiro | cat',
    '$(whoami)',
    '`id`',
    'kiro > /tmp/out',
    'kiro < /etc/passwd',
    'kiro *',
    'kiro\nid',
    'kiro\x00evil',
    '-rf',
    '"kiro"',
    "'kiro'",
    'a' * 513,
])
def test_validate_command_rejects_unsafe_inputs(bad_cmd):
    with pytest.raises(ValueError):
        ar.validate_command(bad_cmd)


@pytest.mark.parametrize('good_cmd', [
    'kiro-cli',
    '/usr/local/bin/kiro-cli',
    'C:\\Program Files\\Kiro\\kiro.exe',
    './scripts/my_acp_agent.py',
])
def test_validate_command_accepts_safe_executables(good_cmd):
    assert ar.validate_command(good_cmd) == good_cmd


@pytest.mark.parametrize('bad_env', [
    {'1INVALID': 'x'},
    {'BAD-NAME': 'x'},
    {'BAD NAME': 'x'},
    {'BAD=NAME': 'x'},
    {'': 'x'},
    {'GOOD_KEY': 'has\x00nul'},
    {'GOOD_KEY': 123},
    'not-a-dict',
])
def test_validate_env_rejects_bad_entries(bad_env):
    with pytest.raises(ValueError):
        ar.validate_env(bad_env)


def test_save_custom_harness_validates_fields():
    with pytest.raises(ValueError, match='id'):
        ar.save_custom_harness({'id': '../evil', 'command': 'kiro'})
    with pytest.raises(ValueError, match='id'):
        ar.save_custom_harness({'id': 'kiro\n', 'command': 'kiro'})
    with pytest.raises(ValueError, match='args'):
        ar.save_custom_harness({'id': 'kiro', 'command': 'kiro', 'args': '--acp'})
    with pytest.raises(ValueError, match='args'):
        ar.save_custom_harness({'id': 'kiro', 'command': 'kiro', 'args': ['--acp\x00']})
    with pytest.raises(ValueError, match='enabled'):
        ar.save_custom_harness({'id': 'kiro', 'command': 'kiro', 'enabled': 'yes'})
    with pytest.raises(ValueError, match='registry_id'):
        ar.save_custom_harness({'id': 'kiro', 'command': 'kiro', 'registry_id': 'bad/id'})


# --- Security verification helpers ------------------------------------------------

def test_verify_sha256():
    payload = b'agent-binary-payload'
    digest = hashlib.sha256(payload).hexdigest()
    assert ar.verify_sha256(payload, digest) is True
    assert ar.verify_sha256(payload, digest.upper()) is True
    assert ar.verify_sha256(payload, '0' * 64) is False
    assert ar.verify_sha256(payload, 'not-hex') is False
    assert ar.verify_sha256(payload, digest[:63]) is False
    assert ar.verify_sha256(payload, '') is False


def test_validate_archive_members_accepts_safe_relative_paths():
    ar.validate_archive_members(['kiro', './bin/kiro-cli', 'share/docs/README.md'])
    ar.validate_archive_members(
        ['bin/kiro', 'bin/kiro-link'],
        linknames={'bin/kiro-link': 'kiro'},
    )


@pytest.mark.parametrize('bad_members', [
    [''],
    ['   '],
    ['/etc/passwd'],
    ['//server/share/file'],
    ['\\windows\\system32\\evil.dll'],
    ['\\\\server\\share\\file'],
    ['C:\\Windows\\evil.exe'],
    ['C:/evil.exe'],
    ['c:evil.exe'],
    ['..'],
    ['../evil'],
    ['a/../../evil'],
    ['a\\..\\evil'],
    ['./../evil'],
    ['~/evil'],
    ['foo\x00bar'],
    ['foo\nbar'],
    ['file.txt:stream'],
    ['bin/link -> ../../etc/passwd'],
])
def test_validate_archive_members_rejects_traversal_and_escapes(bad_members):
    with pytest.raises(ValueError):
        ar.validate_archive_members(bad_members)


@pytest.mark.parametrize(('member', 'target'), [
    ('bin/link', '/etc/passwd'),
    ('bin/link', '../../etc/shadow'),
    ('bin/link', 'C:\\Windows\\System32\\cmd.exe'),
    ('bin/link', '\\absolute\\path'),
    ('bin/link', 'ok\x00bad'),
])
def test_validate_archive_members_rejects_symlink_escapes(member, target):
    with pytest.raises(ValueError):
        ar.validate_archive_members([member], linknames={member: target})


# --- Registry fetcher, caching & offline fallback ---------------------------------

def test_fetch_registry_remote_disk_memory_and_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(ar, '_which', lambda name: '/usr/local/bin/kiro-cli' if name == 'kiro-cli' else None)

    remote_agents = [
        {
            'id': 'kiro',
            'name': 'Kiro',
            'description': 'AWS Kiro CLI',
            'version': '1.2.3',
            'repository': 'https://kiro.dev',
            'distribution': {
                'binary': {
                    'linux-x86_64': {'cmd': './kiro-cli', 'args': ['acp'], 'sha256': 'a' * 64},
                    'darwin-aarch64': {'cmd': './kiro-cli', 'args': ['acp'], 'sha256': 'a' * 64},
                    'windows-x86_64': {'cmd': './kiro-cli', 'args': ['acp'], 'sha256': 'a' * 64},
                },
            },
        },
        {
            'id': 'claude-acp',
            'name': 'Claude ACP',
            'version': '0.5.0',
            'homepage': 'https://example.com/claude-acp',
            'distribution': {'npx': {'package': '@zed-industries/claude-code-acp', 'args': ['--stdio']}},
        },
        {
            'id': 'mistral-vibe',
            'name': 'Mistral Vibe',
            'version': '0.2.0',
            'distribution': {'uvx': {'package': 'mistral-vibe', 'args': ['acp']}},
        },
    ]
    # Add extra entries beyond MAX_REGISTRY_AGENTS to verify 512 cap.
    for i in range(550):
        remote_agents.append({'id': f'agent-{i}', 'name': f'Agent {i}', 'command': f'agent-{i}'})

    calls: list[str] = []

    def fake_fetch(url: str, timeout: float) -> bytes:
        calls.append(url)
        return json.dumps({'version': '1.0.0', 'agents': remote_agents}).encode('utf-8')

    monkeypatch.setattr(ar, '_fetch_registry_bytes', fake_fetch)

    first = ar.fetch_registry()
    assert first['source'] == 'remote'
    assert len(first['agents']) == ar.MAX_REGISTRY_AGENTS == 512
    assert len(calls) == 1
    assert ar.registry_cache_file().exists()

    by_id = {a['id']: a for a in first['agents']}
    assert by_id['kiro']['command'] == 'kiro-cli'
    assert by_id['kiro']['args'] == ['acp']
    assert by_id['kiro']['installed'] is True
    assert by_id['kiro']['sha256'] == 'a' * 64
    assert by_id['kiro']['homepage'] == 'https://kiro.dev'
    assert by_id['claude-acp']['command'] == 'npx'
    assert by_id['claude-acp']['args'] == ['-y', '@zed-industries/claude-code-acp', '--stdio']
    assert by_id['claude-acp']['installed'] is False
    assert by_id['mistral-vibe']['command'] == 'uvx'
    assert by_id['mistral-vibe']['args'] == ['mistral-vibe', 'acp']
    assert by_id['mistral-vibe']['installed'] is False

    # Memory cache hit (no second network call).
    second = ar.fetch_registry()
    assert second['source'] == 'cache'
    assert len(calls) == 1

    # Clear memory cache -> disk cache hit (still no second network call).
    ar.reset_registry_cache()
    third = ar.fetch_registry()
    assert third['source'] == 'cache'
    assert len(third['agents']) == 512
    assert len(calls) == 1

    # fresh=True forces remote refetch.
    fourth = ar.fetch_registry(fresh=True)
    assert fourth['source'] == 'remote'
    assert len(calls) == 2


def test_fetch_registry_offline_fallback_to_bundled_and_stale_disk(monkeypatch):
    monkeypatch.setattr(ar, '_which', lambda name: '/usr/bin/fx' if name == 'fx' else None)

    attempts = 0

    def broken_fetch(url: str, timeout: float) -> bytes:
        nonlocal attempts
        attempts += 1
        raise OSError('network unreachable')

    monkeypatch.setattr(ar, '_fetch_registry_bytes', broken_fetch)

    # No disk cache -> bundled fallback with short retry TTL (60s).
    result = ar.fetch_registry()
    assert result['source'] == 'bundled'
    assert attempts == 1
    ids = {a['id'] for a in result['agents']}
    assert {'kiro', 'fx', 'mistral-vibe', 'devin', 'claude-acp', 'opencode-acp'} <= ids
    fx_agent = next(a for a in result['agents'] if a['id'] == 'fx')
    assert fx_agent['installed'] is True
    assert ar._registry_cache is not None
    assert ar._registry_cache[1] - time.time() <= ar.REGISTRY_FAILED_TTL + 1

    # Second call within the 60s failure TTL avoids hammering the network and
    # still reports source == 'bundled' accurately.
    second = ar.fetch_registry()
    assert second['source'] == 'bundled'
    assert attempts == 1

    # Windows backslash cmd paths extract cleanly on POSIX too.
    parsed_win = ar._parse_registry_entry({
        'id': 'win-agent',
        'name': 'Win Agent',
        'distribution': {'binary': {'windows-x86_64': {'cmd': '.\\win-agent.exe'}}},
    })
    assert parsed_win is not None
    assert parsed_win.command == 'win-agent.exe'

    # With a stale disk cache (> 1 hour old), offline fallback uses disk cache.
    stale_at = time.time() - (ar.REGISTRY_CACHE_TTL + 600)
    ar.registry_cache_file().write_text(
        json.dumps({
            'cached_at': stale_at,
            'agents': [{'id': 'cached-agent', 'name': 'Cached Agent', 'command': 'fx'}],
        }),
        encoding='utf-8',
    )
    ar.reset_registry_cache()
    stale = ar.fetch_registry()
    assert stale['source'] == 'cache'
    assert stale['cached_at'] == pytest.approx(stale_at)
    assert stale['agents'][0]['id'] == 'cached-agent'


# --- CRUD, sealing, resolution & argv building ------------------------------------

def test_crud_seals_secrets_and_preserves_env_on_update(tmp_path):
    saved = ar.save_custom_harness({
        'id': 'Kiro_Local',
        'label': 'Kiro Local',
        'command': 'kiro-cli',
        'args': ['acp', '--stdio'],
        'env': {'KIRO_API_KEY': 'super-secret-token-123', 'KIRO_REGION': 'us-east-1'},
        'models': ['claude-sonnet', 'claude-sonnet', 'gpt-5'],
        'enabled': True,
        'registry_id': 'kiro',
        'auth_method': 'api_key',
    })
    assert saved.id == 'kiro_local'
    assert saved.provider_key == 'acp:kiro_local'
    assert saved.models == ('claude-sonnet', 'gpt-5')
    assert saved.env == {'KIRO_API_KEY': 'super-secret-token-123', 'KIRO_REGION': 'us-east-1'}

    # On disk: env values are sealed with secret_box (no plaintext secret!).
    disk_text = (tmp_path / 'app_settings.json').read_text(encoding='utf-8')
    assert 'super-secret-token-123' not in disk_text
    raw_disk = json.loads(disk_text)
    assert raw_disk[ar.SETTINGS_KEY][0]['env']['KIRO_API_KEY'].startswith('enc:v1:')

    # Public summary exposes env_keys ONLY.
    pub = ar.public_harness_dict(saved)
    assert pub['env_keys'] == ['KIRO_API_KEY', 'KIRO_REGION']
    assert 'env' not in pub
    assert 'super-secret-token-123' not in json.dumps(pub)

    # Lookup works by both 'acp:<id>' and bare '<id>'.
    assert ar.get_custom_harness('acp:kiro_local') == saved
    assert ar.get_custom_harness('kiro_local') == saved
    assert ar.get_custom_harness('nonexistent') is None

    # Updating without 'env' preserves existing sealed secrets.
    updated = ar.save_custom_harness({
        'id': 'kiro_local',
        'label': 'Kiro Updated',
        'command': 'kiro-cli',
        'args': ['acp'],
    })
    assert updated.label == 'Kiro Updated'
    assert updated.env == {'KIRO_API_KEY': 'super-secret-token-123', 'KIRO_REGION': 'us-east-1'}
    assert len(ar.list_custom_harnesses()) == 1

    # Explicit empty env clears it.
    cleared = ar.save_custom_harness({
        'id': 'kiro_local',
        'label': 'Kiro Cleared',
        'command': 'kiro-cli',
        'env': {},
    })
    assert cleared.env == {}

    # Delete returns True once, then False.
    assert ar.delete_custom_harness('acp:kiro_local') is True
    assert ar.delete_custom_harness('kiro_local') is False
    assert ar.list_custom_harnesses() == []


def test_resolve_custom_acp_program_and_build_argv(monkeypatch, tmp_path):
    # Plain binary on PATH.
    monkeypatch.setattr(ar, '_which', lambda name: '/usr/local/bin/fx' if name == 'fx' else None)
    spec = ar.save_custom_harness({'id': 'fx', 'label': 'fx', 'command': 'fx', 'args': ['acp', '--verbose']})
    assert ar.resolve_custom_acp_program('acp:fx') == '/usr/local/bin/fx'
    assert ar.resolve_custom_acp_program('fx') == '/usr/local/bin/fx'
    assert ar.build_custom_acp_argv(
        spec, program='/usr/local/bin/fx', extra_dirs=['/tmp/work'], model='m1', effort='high',
    ) == ['/usr/local/bin/fx', 'acp', '--verbose']

    # Disabled harness resolves to None.
    ar.save_custom_harness({'id': 'fx', 'label': 'fx', 'command': 'fx', 'enabled': False})
    assert ar.resolve_custom_acp_program('acp:fx') is None

    # Absolute executable path.
    exe = tmp_path / 'my-acp'
    exe.write_text('#!/bin/sh\necho hi\n', encoding='utf-8')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    ar.save_custom_harness({'id': 'local-bin', 'label': 'Local', 'command': str(exe)})
    assert ar.resolve_custom_acp_program('acp:local-bin') == str(exe)

    # Non-executable file is rejected on POSIX.
    if sys.platform != 'win32':
        non_exe = tmp_path / 'not-exec'
        non_exe.write_text('data', encoding='utf-8')
        non_exe.chmod(0o600)
        ar.save_custom_harness({'id': 'non-exec', 'label': 'NonExec', 'command': str(non_exe)})
        assert ar.resolve_custom_acp_program('acp:non-exec') is None


# --- FastAPI routes in cognitrix/api/routes/system.py -----------------------------

def _make_client(
    monkeypatch,
    *,
    desktop: bool = True,
    authed: bool = True,
    admin: bool = True,
) -> TestClient:
    from cognitrix.api.routes import system

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1' if desktop else '0')
    app = FastAPI()
    app.include_router(system.system_api)
    if authed:
        role = 'admin' if admin else 'member'
        ctx = AuthContext(user=SimpleNamespace(id='u1', name='Amos', role=role))
        app.dependency_overrides[jwt_only] = lambda: ctx
        app.dependency_overrides[get_auth_context] = lambda: ctx
    return TestClient(app)


def test_acp_routes_crud_and_registry(monkeypatch):
    monkeypatch.setattr(ar, '_which', lambda name: '/usr/bin/kiro-cli' if name == 'kiro-cli' else None)
    monkeypatch.setattr(
        ar,
        'fetch_registry',
        lambda fresh=False: {
            'agents': [{'id': 'kiro', 'name': 'Kiro', 'installed': True}],
            'cached_at': 1234.5,
            'source': 'remote' if fresh else 'cache',
        },
    )

    client = _make_client(monkeypatch, desktop=True)

    # GET registry
    reg = client.get('/system/coding-agents/acp/registry')
    assert reg.status_code == 200
    assert reg.json() == {
        'agents': [{'id': 'kiro', 'name': 'Kiro', 'installed': True}],
        'cached_at': 1234.5,
        'source': 'cache',
    }
    reg_fresh = client.get('/system/coding-agents/acp/registry?refresh=true')
    assert reg_fresh.status_code == 200
    assert reg_fresh.json()['source'] == 'remote'

    # Initially empty custom list
    empty = client.get('/system/coding-agents/acp/custom')
    assert empty.status_code == 200
    assert empty.json() == {'harnesses': []}

    # POST create custom harness
    created = client.post('/system/coding-agents/acp/custom', json={
        'id': 'kiro',
        'label': 'Kiro',
        'command': 'kiro-cli',
        'args': ['acp'],
        'env': {'API_SECRET': 'top-secret-value'},
        'models': ['sonnet'],
        'enabled': True,
        'registry_id': 'kiro',
        'auth_method': 'api_key',
    })
    assert created.status_code == 200
    harness_row = created.json()['harness']
    assert harness_row == {
        'id': 'kiro',
        'provider_key': 'acp:kiro',
        'label': 'Kiro',
        'command': 'kiro-cli',
        'args': ['acp'],
        'env_keys': ['API_SECRET'],
        'models': ['sonnet'],
        'enabled': True,
        'registry_id': 'kiro',
        'auth_method': 'api_key',
        'installed': True,
        'path': '/usr/bin/kiro-cli',
    }
    assert 'top-secret-value' not in created.text

    # POST update without env keeps sealed secret
    updated = client.post('/system/coding-agents/acp/custom', json={
        'id': 'kiro',
        'label': 'Kiro v2',
        'command': 'kiro-cli',
        'args': ['acp'],
    })
    assert updated.status_code == 200
    assert updated.json()['harness']['env_keys'] == ['API_SECRET']
    assert updated.json()['harness']['label'] == 'Kiro v2'

    # GET custom lists it cleanly
    listed = client.get('/system/coding-agents/acp/custom')
    assert listed.status_code == 200
    assert len(listed.json()['harnesses']) == 1
    assert listed.json()['harnesses'][0]['provider_key'] == 'acp:kiro'
    assert 'top-secret-value' not in listed.text

    # POST invalid command -> 400
    bad = client.post('/system/coding-agents/acp/custom', json={
        'id': 'evil',
        'label': 'Evil',
        'command': 'kiro; rm -rf /',
    })
    assert bad.status_code == 400

    # DELETE existing -> 200, second delete -> 404
    deleted = client.delete('/system/coding-agents/acp/custom/kiro')
    assert deleted.status_code == 200
    assert deleted.json() == {'deleted': True}
    missing = client.delete('/system/coding-agents/acp/custom/kiro')
    assert missing.status_code == 404


def test_acp_routes_refused_on_shared_server(monkeypatch):
    client = _make_client(monkeypatch, desktop=False)
    assert client.get('/system/coding-agents/acp/registry').status_code == 403
    assert client.get('/system/coding-agents/acp/custom').status_code == 403
    assert client.post('/system/coding-agents/acp/custom', json={
        'id': 'kiro', 'label': 'Kiro', 'command': 'kiro-cli',
    }).status_code == 403
    assert client.delete('/system/coding-agents/acp/custom/kiro').status_code == 403


def test_acp_routes_require_authentication(monkeypatch):
    client = _make_client(monkeypatch, desktop=True, authed=False)
    assert client.get('/system/coding-agents/acp/registry').status_code in (401, 403)
    assert client.get('/system/coding-agents/acp/custom').status_code in (401, 403)


def test_registry_preserves_args_for_bundled_runners_and_legacy_cache(monkeypatch):
    """Codex P2 (PR #388): Registry responses must normalize executable + args
    separately so addFromRegistry preserves binary args (e.g. ['acp']) and
    package-runner commands (npx/uvx) remain resolvable."""
    bins = {
        'kiro-cli': '/usr/local/bin/kiro-cli',
        'opencode': '/usr/local/bin/opencode',
        'npx': '/usr/local/bin/npx',
        'uvx': '/usr/local/bin/uvx',
    }
    monkeypatch.setattr(ar, '_which', lambda name: bins.get(name))
    monkeypatch.setattr(ar, '_fetch_registry_bytes', lambda *_a, **_kw: (_ for _ in ()).throw(OSError('offline')))

    bundled = ar.fetch_registry()
    assert bundled['source'] == 'bundled'
    by_id = {a['id']: a for a in bundled['agents']}

    assert by_id['kiro']['command'] == 'kiro-cli'
    assert by_id['kiro']['args'] == ['acp']
    assert by_id['opencode-acp']['command'] == 'opencode'
    assert by_id['opencode-acp']['args'] == ['acp']
    assert by_id['claude-acp']['command'] == 'npx'
    assert by_id['claude-acp']['args'] == ['-y', '@zed-industries/claude-code-acp']
    assert by_id['claude-acp']['installed'] is True
    assert by_id['mistral-vibe']['command'] == 'vibe-acp'
    assert by_id['mistral-vibe']['args'] == []

    # Simulate Settings addFromRegistry saving bundled agents and launching them.
    for agent_id, expected_argv in (
        ('kiro', ['/usr/local/bin/kiro-cli', 'acp']),
        ('opencode-acp', ['/usr/local/bin/opencode', 'acp']),
        ('claude-acp', ['/usr/local/bin/npx', '-y', '@zed-industries/claude-code-acp']),
    ):
        entry = by_id[agent_id]
        saved = ar.save_custom_harness({
            'id': entry['id'],
            'label': entry['name'],
            'command': entry['command'],
            'args': entry['args'],
            'registry_id': entry['id'],
        })
        program = ar.resolve_custom_acp_program(saved.provider_key)
        assert program is not None
        assert ar.build_custom_acp_argv(saved, program=program) == expected_argv

    # Legacy disk cache entries written before args normalization still split cleanly.
    ar.registry_cache_file().write_text(
        json.dumps({
            'cached_at': time.time(),
            'agents': [
                {
                    'id': 'legacy-kiro',
                    'name': 'Legacy Kiro',
                    'command': 'kiro-cli',
                    'distribution': {'binary': {'cmd': 'kiro-cli', 'args': ['acp']}},
                },
                {
                    'id': 'legacy-npx',
                    'name': 'Legacy NPX',
                    'command': 'npx -y @zed-industries/claude-code-acp --stdio',
                    'distribution': {'npx': {'package': '@zed-industries/claude-code-acp', 'args': ['--stdio']}},
                },
            ],
        }),
        encoding='utf-8',
    )
    ar.reset_registry_cache()
    cached = ar.fetch_registry()
    assert cached['source'] == 'cache'
    cached_by_id = {a['id']: a for a in cached['agents']}
    assert cached_by_id['legacy-kiro']['command'] == 'kiro-cli'
    assert cached_by_id['legacy-kiro']['args'] == ['acp']
    assert cached_by_id['legacy-npx']['command'] == 'npx'
    assert cached_by_id['legacy-npx']['args'] == ['-y', '@zed-industries/claude-code-acp', '--stdio']


# --- PR #388 Audit Regression Tests (H4, M2, M3, M5, M12, L4, H6, M1, M13b) -------

def test_h4_package_validation_shell_meta_and_windows_cmd_args(monkeypatch):
    # % and ^ rejected in validate_command
    for bad_cmd in ('kiro%PATH%', 'kiro^whoami'):
        with pytest.raises(ValueError):
            ar.validate_command(bad_cmd)

    # _extract_from_distribution validates npx/uvx package specs strictly
    for bad_npx in ('--package=evil', '-p', 'pkg;rm', 'file:../x', 'https://evil.com/a.tgz', '@scope/..', 'bad pkg'):
        assert ar._extract_from_distribution({'npx': {'package': bad_npx}}) == ('', (), None)
    assert ar._extract_from_distribution({'npx': {'package': '@zed-industries/claude-code-acp@1.2.3'}}) == (
        'npx', ('-y', '@zed-industries/claude-code-acp@1.2.3'), None,
    )

    for bad_uvx in ('--from=evil', '-y', 'pkg @ https://evil.com/x.whl', 'pkg;id', 'pkg&calc'):
        assert ar._extract_from_distribution({'uvx': {'package': bad_uvx}}) == ('', (), None)
    assert ar._extract_from_distribution({'uvx': {'package': 'mistral-vibe[acp]==0.2.0', 'args': ['acp']}}) == (
        'uvx', ('mistral-vibe[acp]==0.2.0', 'acp'), None,
    )

    # _parse_registry_entry validates command and rejects malicious npx/uvx entries
    assert ar._parse_registry_entry({'id': 'bad1', 'command': 'kiro; rm -rf /'}) is None
    assert ar._parse_registry_entry({'id': 'bad2', 'command': 'kiro^evil'}) is None
    assert ar._parse_registry_entry({'id': 'bad3', 'distribution': {'npx': {'package': '--evil'}}}) is None

    # Windows .cmd/.bat args reject cmd.exe metacharacters on all platforms
    for bad_arg in ('foo&calc', 'foo|bar', 'a>b', 'a<b', '%PATH%', 'a^b', '(x)', 'a!b'):
        with pytest.raises(ValueError):
            ar.save_custom_harness({'id': 'win-cmd', 'command': 'npx.cmd', 'args': [bad_arg]})
        with pytest.raises(ValueError):
            ar.save_custom_harness({'id': 'win-bat', 'command': 'C:\\tools\\agent.BAT', 'args': [bad_arg]})

    # On Windows, plain 'npx' and 'uvx' also reject cmd.exe metacharacters in args
    monkeypatch.setattr(ar.platform, 'system', lambda: 'Windows')
    with pytest.raises(ValueError):
        ar.save_custom_harness({'id': 'win-npx', 'command': 'npx', 'args': ['-y', 'pkg&calc']})
    with pytest.raises(ValueError):
        ar.save_custom_harness({'id': 'win-uvx', 'command': 'uvx', 'args': ['pkg|calc']})
    # Safe args still pass on Windows
    ok_spec = ar.save_custom_harness({'id': 'win-npx-ok', 'command': 'npx', 'args': ['-y', '@org/agent', '--stdio']})
    assert ok_spec.args == ('-y', '@org/agent', '--stdio')


def test_m2_env_denylist_and_command_change_drops_inherited_env():
    denied_keys = [
        'LD_PRELOAD', 'ld_library_path', 'DYLD_INSERT_LIBRARIES', 'dyld_framework_path',
        'BASH_ENV', 'env', 'IFS', 'NODE_OPTIONS', 'node_options', 'PYTHONSTARTUP',
        'PYTHONPATH', 'PYTHONHOME', 'PERL5OPT', 'RUBYOPT', 'ComSpec', 'PATHEXT',
        'PATH', 'path', 'COGNITRIX_SECRET', 'cognitrix_api_key',
    ]
    for key in denied_keys:
        with pytest.raises(ValueError, match='not allowed'):
            ar.validate_env({key: 'value'})

    # Allowed env key saves normally
    saved = ar.save_custom_harness({
        'id': 'agent-sec',
        'command': 'kiro-cli',
        'env': {'MY_AGENT_TOKEN': 'secret-1'},
    })
    assert saved.env == {'MY_AGENT_TOKEN': 'secret-1'}

    # Updating with a DIFFERENT command and omitted env must NOT carry over prev.env
    changed = ar.save_custom_harness({
        'id': 'agent-sec',
        'command': 'other-cli',
    })
    assert changed.command == 'other-cli'
    assert changed.env == {}


def test_m3_fetch_https_ssrf_redirects_deadline_homepage_and_disk_cache(monkeypatch):
    import socket
    import urllib.error
    import urllib.request

    # Reject non-HTTPS schemes and private/loopback/link-local/reserved IPs
    for bad_url in (
        'http://cdn.agentclientprotocol.com/registry.json',
        'file:///etc/passwd',
        'https://127.0.0.1/registry.json',
        'https://[::1]/registry.json',
        'https://169.254.169.254/latest/meta-data/',
        'https://10.0.0.5/registry.json',
        'https://localhost/registry.json',
        'https://user:pass@cdn.agentclientprotocol.com/registry.json',
    ):
        with pytest.raises(ValueError):
            ar._fetch_registry_bytes(bad_url, timeout=1.0)

    # DNS resolving to private IP rejected
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.168.1.10', 443))],
    )
    with pytest.raises(ValueError, match='disallowed IP'):
        ar._fetch_registry_bytes('https://rebind.example.com/registry.json', timeout=1.0)

    # Redirect handler enforces HTTPS-only, SSRF check, and max 3 redirects
    monkeypatch.setattr(
        socket,
        'getaddrinfo',
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))],
    )
    handler = ar._SafeHttpsRedirectHandler(max_redirects=3)
    req = urllib.request.Request('https://cdn.example.com/a')
    with pytest.raises(ValueError, match='https required'):
        handler.redirect_request(req, None, 302, 'Found', {}, 'http://cdn.example.com/b')
    with pytest.raises(ValueError, match='disallowed'):
        ar._SafeHttpsRedirectHandler(3).redirect_request(req, None, 302, 'Found', {}, 'https://127.0.0.1/x')

    cap_handler = ar._SafeHttpsRedirectHandler(max_redirects=3)
    for idx in range(3):
        next_req = cap_handler.redirect_request(req, None, 302, 'Found', {}, f'https://cdn.example.com/r{idx}')
        assert next_req is not None
    with pytest.raises(urllib.error.HTTPError, match='Too many redirects'):
        cap_handler.redirect_request(req, None, 302, 'Found', {}, 'https://cdn.example.com/r4')

    # Total monotonic wall-clock deadline enforced during chunked reads
    now_box = [100.0]
    monkeypatch.setattr(ar.time, 'monotonic', lambda: now_box[0])

    class _SlowResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, _n):
            now_box[0] += 0.6
            return b'{"agents":[]}'

    class _FakeOpener:
        def open(self, _req, timeout=None):
            return _SlowResp()

    monkeypatch.setattr(urllib.request, 'build_opener', lambda *_h: _FakeOpener())
    with pytest.raises(TimeoutError, match='total timeout'):
        ar._fetch_registry_bytes('https://cdn.example.com/slow.json', timeout=1.0)

    # Homepage validation & metadata bounds in _parse_registry_entry
    entry_bad_hp = ar._parse_registry_entry({
        'id': 'hp-test',
        'name': 'A' * 300 + '\x00\n',
        'description': 'D' * 2000,
        'version': '1' * 100,
        'homepage': 'javascript:alert(1)',
        'command': 'kiro-cli',
    })
    assert entry_bad_hp is not None
    assert entry_bad_hp.homepage == ''
    assert len(entry_bad_hp.name) == ar.MAX_LABEL_LEN
    assert len(entry_bad_hp.description) == ar.MAX_DESCRIPTION_LEN
    assert len(entry_bad_hp.version) == ar.MAX_VERSION_LEN

    assert ar._parse_registry_entry({
        'id': 'hp-ws',
        'homepage': 'https://example.com/has space',
        'command': 'kiro-cli',
    }).homepage == ''
    assert ar._parse_registry_entry({
        'id': 'hp-ok',
        'homepage': 'https://example.com/docs',
        'command': 'kiro-cli',
    }).homepage == 'https://example.com/docs'

    # _read_disk_cache rejects bool, NaN, Infinity, negative, and far-future cached_at
    for bad_ts_json in (
        '{"cached_at": true, "agents": [{"id": "a", "command": "fx"}]}',
        '{"cached_at": false, "agents": [{"id": "a", "command": "fx"}]}',
        '{"cached_at": NaN, "agents": [{"id": "a", "command": "fx"}]}',
        '{"cached_at": Infinity, "agents": [{"id": "a", "command": "fx"}]}',
        '{"cached_at": -5, "agents": [{"id": "a", "command": "fx"}]}',
        json.dumps({'cached_at': time.time() + 600, 'agents': [{'id': 'a', 'command': 'fx'}]}),
    ):
        ar.registry_cache_file().write_text(bad_ts_json, encoding='utf-8')
        assert ar._read_disk_cache() is None


def test_m5_archive_link_hardening_and_hardlinks():
    # Reject '..' anywhere in symlink target (even if lexically within root)
    with pytest.raises(ValueError, match=r'\.\.'):
        ar.validate_archive_members(['bin/sub/link'], linknames={'bin/sub/link': '../kiro'})
    # Reject '~' and ':' in symlink targets
    with pytest.raises(ValueError):
        ar.validate_archive_members(['bin/link'], linknames={'bin/link': '~/secret'})
    with pytest.raises(ValueError):
        ar.validate_archive_members(['bin/link'], linknames={'bin/link': 'file.txt:ads'})

    # Hardlinks validated relative to archive root
    ar.validate_archive_members(['bin/kiro', 'a/b/hard'], hardlinks={'a/b/hard': 'bin/kiro'})
    for bad_hard in ('../kiro', '/etc/passwd', '~/secret', 'bin/kiro:stream', 'C:\\evil.exe'):
        with pytest.raises(ValueError):
            ar.validate_archive_members(['a/b/hard'], hardlinks={'a/b/hard': bad_hard})


def test_m12_distribution_priority_platform_keys_runner_split_sha_id_and_slug(monkeypatch):
    # Unknown architecture returns ()
    monkeypatch.setattr(ar.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(ar.platform, 'machine', lambda: 'riscv64')
    assert ar._platform_keys() == ()

    # Explicit x86_64/amd64/x64 matching
    monkeypatch.setattr(ar.platform, 'machine', lambda: 'x86_64')
    assert 'linux-x86_64' in ar._platform_keys()

    # Prefer npx/uvx over foreign-platform binary
    cmd, args, sha = ar._extract_from_distribution({
        'binary': {'darwin-aarch64': {'cmd': './mac-only-agent', 'args': ['acp']}},
        'npx': {'package': '@org/cross-platform-acp', 'args': ['--stdio']},
    })
    assert cmd == 'npx'
    assert args == ('-y', '@org/cross-platform-acp', '--stdio')
    assert sha is None

    # Split runner command even when explicit args is []
    entry = ar._parse_registry_entry({
        'id': 'runner-empty-args',
        'command': 'npx -y @org/agent --stdio',
        'args': [],
    })
    assert entry is not None
    assert entry.command == 'npx'
    assert entry.args == ('-y', '@org/agent', '--stdio')

    # Invalid top-level sha256 does NOT shadow valid distribution sha256
    good_sha = 'b' * 64
    entry_sha = ar._parse_registry_entry({
        'id': 'sha-test',
        'sha256': 'not-a-valid-sha',
        'distribution': {'binary': {'linux-x86_64': {'cmd': 'agent', 'sha256': good_sha}}},
    })
    assert entry_sha is not None
    assert entry_sha.sha256 == good_sha

    # _REGISTRY_ID_RE enforced in _parse_registry_entry
    assert ar._parse_registry_entry({'id': 'bad/slash', 'command': 'fx'}) is None
    assert ar._parse_registry_entry({'id': '-leading-dash', 'command': 'fx'}) is None

    # sanitize_slug handles dotted, >64-char, and non-ASCII seeds
    assert ar.sanitize_slug('com.acme.agent-1') == 'com-acme-agent-1'
    assert len(ar.sanitize_slug('a' * 90)) == 64
    assert ar.sanitize_slug('日本語') == ''

    # Route: dotted/>64-char registry_id normalization, fallback order, and HTTP 409 on auto-derived collision
    monkeypatch.setattr(ar, '_which', lambda name: f'/usr/bin/{name}')
    client = _make_client(monkeypatch, desktop=True, admin=True)

    # Dotted registry_id passed as id is normalized
    r1 = client.post('/system/coding-agents/acp/custom', json={
        'id': 'com.acme.agent',
        'registry_id': 'com.acme.agent',
        'label': 'Acme',
        'command': 'acme-cli',
    })
    assert r1.status_code == 200
    assert r1.json()['harness']['id'] == 'com-acme-agent'

    # Omitted id tries registry_id first -> collides with 'com-acme-agent' -> HTTP 409
    r_dup = client.post('/system/coding-agents/acp/custom', json={
        'registry_id': 'com.acme.agent',
        'label': 'Another Label',
        'command': 'other-cli',
    })
    assert r_dup.status_code == 409

    # Omitted id with non-ASCII label falls back to basename(command)
    r_fb = client.post('/system/coding-agents/acp/custom', json={
        'label': '日本語エージェント',
        'command': '/opt/tools/my-agent.bin',
    })
    assert r_fb.status_code == 200
    assert r_fb.json()['harness']['id'] == 'my-agent-bin'

    # Second auto-derived creation with same derived slug -> HTTP 409
    r_fb_dup = client.post('/system/coding-agents/acp/custom', json={
        'label': '日本語エージェント',
        'command': '/opt/tools/my-agent.bin',
    })
    assert r_fb_dup.status_code == 409


def test_l4_refresh_installed_memoizes_which_allows_spaces_and_single_settings_read(monkeypatch, tmp_path):
    which_calls: list[str] = []

    def counting_which(name: str) -> str | None:
        which_calls.append(name)
        return f'/usr/bin/{name}' if name == 'kiro-cli' else None

    monkeypatch.setattr(ar, '_which', counting_which)

    # _parse_registry_entry does NOT call _which
    parsed = ar._parse_registry_entry({'id': 'k1', 'command': 'kiro-cli'})
    assert parsed is not None
    assert parsed.installed is False
    assert which_calls == []

    # _refresh_installed memoizes _which per distinct command
    agents = [
        ar.RegistryAgent(id=f'a{i}', name=f'A{i}', command='kiro-cli')
        for i in range(10)
    ] + [
        ar.RegistryAgent(id=f'b{i}', name=f'B{i}', command='missing-bin')
        for i in range(10)
    ]
    refreshed = ar._refresh_installed(agents)
    assert len(which_calls) == 2
    assert sum(1 for row in refreshed if row['installed']) == 10

    # Paths with spaces resolve as installed
    spaced_dir = tmp_path / 'Program Files' / 'My Agent'
    spaced_dir.mkdir(parents=True)
    spaced_exe = spaced_dir / 'agent-cli'
    spaced_exe.write_text('#!/bin/sh\n', encoding='utf-8')
    spaced_exe.chmod(spaced_exe.stat().st_mode | stat.S_IEXEC)
    assert ar._is_plain_binary_installed(str(spaced_exe)) is True

    # save_custom_harness and delete_custom_harness read app_settings.json once under lock
    read_count = 0
    orig_read = app_settings._read_file

    def counting_read():
        nonlocal read_count
        read_count += 1
        return orig_read()

    monkeypatch.setattr(app_settings, '_read_file', counting_read)
    ar.save_custom_harness({'id': 'once', 'command': 'kiro-cli'})
    assert read_count == 1
    read_count = 0
    assert ar.delete_custom_harness('once') is True
    assert read_count == 1


def test_h6_m1_m13b_system_routes_admin_threadpool_and_live_models_forget(monkeypatch):
    import threading
    from dataclasses import dataclass

    from cognitrix.providers import harness_updates, live_models

    # M1: non-admin receives 403 on POST and DELETE /system/coding-agents/acp/custom
    member_client = _make_client(monkeypatch, desktop=True, admin=False)
    assert member_client.post('/system/coding-agents/acp/custom', json={
        'id': 'kiro', 'command': 'kiro-cli',
    }).status_code == 403
    assert member_client.delete('/system/coding-agents/acp/custom/kiro').status_code == 403

    # M13b: admin save and delete call live_models.forget('acp:<id>')
    forgotten: list[str | None] = []
    monkeypatch.setattr(live_models, 'forget', lambda provider=None: forgotten.append(provider))
    monkeypatch.setattr(ar, '_which', lambda name: '/usr/bin/kiro-cli')

    admin_client = _make_client(monkeypatch, desktop=True, admin=True)
    res_save = admin_client.post('/system/coding-agents/acp/custom', json={
        'id': 'kiro', 'command': 'kiro-cli',
    })
    assert res_save.status_code == 200
    assert forgotten == ['acp:kiro']

    res_del = admin_client.delete('/system/coding-agents/acp/custom/kiro')
    assert res_del.status_code == 200
    assert forgotten == ['acp:kiro', 'acp:kiro']

    # H6: update_coding_cli offloads harness_updates.start_update to a worker thread (no running event loop)
    @dataclass
    class _FakeJob:
        key: str
        status: str = 'running'

    observed: dict[str, object] = {}

    def fake_start_update(key: str, *, force: bool = False):
        import asyncio

        try:
            asyncio.get_running_loop()
            observed['on_event_loop'] = True
        except RuntimeError:
            observed['on_event_loop'] = False
        observed['thread'] = threading.current_thread().name
        observed['args'] = (key, force)
        return _FakeJob(key=key)

    monkeypatch.setattr(harness_updates, 'start_update', fake_start_update)
    res_upd = admin_client.post('/system/coding-clis/claude-code/update', json={'force': True})
    assert res_upd.status_code == 200
    assert res_upd.json() == {'job': {'key': 'claude-code', 'status': 'running'}}
    assert observed['on_event_loop'] is False
    assert observed['args'] == ('claude-code', True)
