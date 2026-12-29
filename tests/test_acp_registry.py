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

def _make_client(monkeypatch, *, desktop: bool = True, authed: bool = True) -> TestClient:
    from cognitrix.api.routes import system

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1' if desktop else '0')
    app = FastAPI()
    app.include_router(system.system_api)
    if authed:
        ctx = AuthContext(user=SimpleNamespace(id='u1', name='Amos'))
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
