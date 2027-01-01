"""Wave 4 tests: desktop PATH enrichment, authenticated host-to-sandbox MCP
bridge, sandbox CLI support (copilot-cli/opencode/agy/plan tokens), and
self-hosted VPS Docker/docs artifacts."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from cognitrix import desktop
from cognitrix.common import coding_agents as ca
from cognitrix.common import key_proxy as kp
from cognitrix.common import sandbox_plans as sp
from cognitrix.common import sandbox_work as sw
from cognitrix.providers.harness_bridge import Bridge

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. desktop._prepare_environment() PATH enrichment
# ---------------------------------------------------------------------------

def test_merge_path_entries_deduplicates_preserving_priority():
    merged = desktop._merge_path_entries(
        ['/custom/bin/:/usr/local/bin', '/usr/bin:/custom/bin:/usr/local/bin/', '/opt/homebrew/bin'],
        path_sep=':',
        case_insensitive=False,
    )
    assert merged.split(':') == ['/custom/bin/', '/usr/local/bin', '/usr/bin', '/opt/homebrew/bin']

    win_merged = desktop._merge_path_entries(
        [r'C:\Users\Me\.local\bin;C:\Program Files\nodejs', r'c:\users\me\.local\bin\;C:\Git\cmd'],
        path_sep=';',
        case_insensitive=True,
    )
    assert win_merged.split(';') == [r'C:\Users\Me\.local\bin', r'C:\Program Files\nodejs', r'C:\Git\cmd']


def test_prepare_environment_enriches_path_and_dedupes(tmp_path, monkeypatch):
    work = tmp_path / 'work'
    work.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PATH', '/usr/bin:/bin:/usr/local/bin')
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        desktop,
        '_probe_login_shell_path',
        lambda timeout=desktop._LOGIN_SHELL_PATH_TIMEOUT: '/nvm/v22/bin:/usr/local/bin:/usr/bin',
    )

    desktop._prepare_environment(str(work))
    entries = os.environ['PATH'].split(os.pathsep)

    # Login shell comes first, duplicates removed, and common user/system bin dirs appended.
    assert entries[0] == '/nvm/v22/bin'
    assert entries.count('/usr/local/bin') == 1
    assert entries.count('/usr/bin') == 1
    for expected in (
        str(tmp_path / '.local/bin'),
        str(tmp_path / '.npm-global/bin'),
        str(tmp_path / '.bun/bin'),
        str(tmp_path / '.antigravity/bin'),
        '/opt/homebrew/bin',
        '/usr/local/bin',
    ):
        assert expected in entries

    monkeypatch.undo()
    from cognitrix.config import settings
    settings.__init__()


def test_probe_login_shell_path_falls_back_cleanly_on_timeout(tmp_path, monkeypatch):
    def _boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=['/bin/zsh', '-lc', 'printf %s "$PATH"'], timeout=2.5)

    monkeypatch.setattr(desktop.subprocess, 'run', _boom)
    assert desktop._probe_login_shell_path(timeout=0.1) == ''

    work = tmp_path / 'work'
    work.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))

    desktop._prepare_environment(str(work))
    entries = os.environ['PATH'].split(os.pathsep)
    assert '/usr/bin' in entries
    assert str(tmp_path / '.local/bin') in entries
    assert str(tmp_path / '.antigravity/bin') in entries

    monkeypatch.undo()
    from cognitrix.config import settings
    settings.__init__()


def test_probe_login_shell_path_uses_last_non_empty_line(monkeypatch):
    monkeypatch.setattr(
        desktop.subprocess,
        'run',
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout='Welcome banner\n\n/opt/node/bin:/usr/bin\n'),
    )
    assert desktop._probe_login_shell_path() == '/opt/node/bin:/usr/bin'


def test_probe_login_shell_path_strips_pyinstaller_env_when_frozen(monkeypatch):
    import sys

    if sys.platform == 'win32':
        pytest.skip('POSIX login shell probe')
    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/cognitrix-engine/_internal')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/usr/lib/host')
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)

    captured: dict = {}

    def fake_run(*a, **kw):
        captured['env'] = kw.get('env')
        return SimpleNamespace(returncode=0, stdout='/opt/node/bin:/usr/bin\n')

    monkeypatch.setattr(desktop.subprocess, 'run', fake_run)
    assert desktop._probe_login_shell_path() == '/opt/node/bin:/usr/bin'
    assert captured['env'] is not None
    assert captured['env'].get('LD_LIBRARY_PATH') == '/usr/lib/host'
    assert 'LD_LIBRARY_PATH_ORIG' not in captured['env']
    assert '_PYI_LINUX_PROCESS_NAME' not in captured['env']


# ---------------------------------------------------------------------------
# 2. harness_bridge.Bridge bind host & bearer token enforcement
# ---------------------------------------------------------------------------

def test_bridge_requires_bearer_on_non_loopback():
    local = Bridge()
    assert local.bind_host == '127.0.0.1'
    assert not local.bearer_required
    assert local.auth_headers == {}

    advertised = Bridge(bind_host='127.0.0.1', advertise_host='host.docker.internal')
    assert advertised.bearer_required
    assert len(advertised.bearer_token) >= 32
    assert advertised.auth_headers == {'Authorization': f'Bearer {advertised.bearer_token}'}

    with pytest.raises(ValueError, match='bearer authentication'):
        Bridge(bind_host='0.0.0.0', require_bearer=False)  # noqa: S104
    with pytest.raises(ValueError, match='bearer authentication'):
        Bridge(bind_host='127.0.0.1', advertise_host='host.docker.internal', require_bearer=False)


@pytest.mark.asyncio
async def test_bridge_enforces_bearer_token_and_rotates():
    async def _call(name, args):
        return f'called:{name}', True

    bridge = await Bridge(
        tools=[{'name': 'ping', 'source_name': 'ping', 'description': 'Ping',
                'input_schema': {'type': 'object', 'properties': {}}}],
        call_tool=_call,
        bind_host='127.0.0.1',
        advertise_host='host.docker.internal',
    ).start()
    try:
        assert bridge.bearer_required
        assert bridge.url.startswith(f'http://host.docker.internal:{bridge.port}/mcp/')
        old_token = bridge.token
        old_bearer = bridge.bearer_token

        payload = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}}
        base_headers = {
            'Host': f'host.docker.internal:{bridge.port}',
            'Accept': 'application/json, text/event-stream',
            'Content-Type': 'application/json',
        }
        async with httpx.AsyncClient() as client:
            # Wrong path -> 404
            r404 = await client.post(
                f'http://127.0.0.1:{bridge.port}/mcp/wrong',
                json=payload,
                headers={**base_headers, 'Authorization': f'Bearer {old_bearer}'},
            )
            assert r404.status_code == 404

            # Missing bearer -> 401
            r401_missing = await client.post(
                f'http://127.0.0.1:{bridge.port}/mcp/{old_token}',
                json=payload,
                headers=base_headers,
            )
            assert r401_missing.status_code == 401
            assert r401_missing.headers.get('www-authenticate') == 'Bearer'

            # Wrong bearer -> 401
            r401_wrong = await client.post(
                f'http://127.0.0.1:{bridge.port}/mcp/{old_token}',
                json=payload,
                headers={**base_headers, 'Authorization': 'Bearer nope'},
            )
            assert r401_wrong.status_code == 401

            # Valid bearer -> 200 with ping tool
            r200 = await client.post(
                f'http://127.0.0.1:{bridge.port}/mcp/{old_token}',
                json=payload,
                headers={**base_headers, 'Authorization': f'Bearer {old_bearer}'},
            )
            assert r200.status_code == 200
            names = [t['name'] for t in r200.json()['result']['tools']]
            assert 'ping' in names

            # Rotate both path token and bearer token
            bridge.rebind(
                tools=[{'name': 'ping', 'source_name': 'ping', 'description': 'Ping',
                        'input_schema': {'type': 'object', 'properties': {}}}],
                call_tool=_call,
                rotate_token=True,
            )
            assert bridge.token != old_token
            assert bridge.bearer_token != old_bearer

            # Old bearer against new path -> 401
            r_stale = await client.post(
                f'http://127.0.0.1:{bridge.port}/mcp/{bridge.token}',
                json=payload,
                headers={**base_headers, 'Authorization': f'Bearer {old_bearer}'},
            )
            assert r_stale.status_code == 401

            # New bearer against new path -> 200
            r_new = await client.post(
                f'http://127.0.0.1:{bridge.port}/mcp/{bridge.token}',
                json=payload,
                headers={**base_headers, 'Authorization': f'Bearer {bridge.bearer_token}'},
            )
            assert r_new.status_code == 200
    finally:
        await bridge.stop()


# ---------------------------------------------------------------------------
# 3. sandbox_work: MCP bridge injection, copilot-cli, opencode, agy, plan tokens
# ---------------------------------------------------------------------------

def test_sandbox_mcp_bridge_injection_for_all_clis(monkeypatch):
    monkeypatch.setenv('COGNITRIX_SANDBOX_MCP_BRIDGE', '1')
    bridge = SimpleNamespace(
        url='http://172.17.0.1:41234/mcp/turn-path-tok',
        bearer_token='turn-secret-bearer',
    )

    for cli_key, argv in (
        ('claude', ['claude', '-p']),
        ('codex', ['codex', 'exec', '-']),
        ('copilot-cli', ['copilot', '-s']),
        ('opencode', ['opencode', 'run', '--format', 'default']),
        ('antigravity', ['agy', '--output-format', 'text']),
    ):
        init_env = {'OPENCODE_CONFIG_CONTENT': json.dumps({'permission': {'edit': 'allow'}})} if cli_key == 'opencode' else {}
        cmd, env = sw.inject_sandbox_mcp_bridge(cli_key, argv, init_env, bridge=bridge)
        assert env[sw.MCP_BRIDGE_URL_ENV] == bridge.url
        assert env[sw.MCP_BRIDGE_TOKEN_ENV] == bridge.bearer_token
        assert '172.17.0.1' in env['NO_PROXY'] and '172.17.0.1' in env['no_proxy']
        # Bearer secret must never appear literally on the shell command line.
        assert 'turn-secret-bearer' not in cmd
        assert subprocess.run(['bash', '-n', '-c', cmd]).returncode == 0
        if cli_key == 'codex':
            assert 'bearer_token_env_var=COGNITRIX_MCP_BRIDGE_TOKEN' in cmd
            assert cmd.rstrip().endswith(' -')
        if cli_key == 'opencode':
            cfg = json.loads(env['OPENCODE_CONFIG_CONTENT'])
            assert cfg['permission'] == {'edit': 'allow'}
            assert cfg['mcp']['cognitrix']['url'] == bridge.url
            assert cfg['mcp']['cognitrix']['headers']['Authorization'] == 'Bearer turn-secret-bearer'

    # Fail closed if bridge has no bearer token.
    with pytest.raises(sw.SandboxWorkError) as exc:
        sw.inject_sandbox_mcp_bridge('claude', ['claude', '-p'], {}, bridge_url=bridge.url, bearer_token='')
    assert exc.value.code == 'mcp_bridge_auth'

    # Disabled via env -> no injection even when host_reachable=True.
    monkeypatch.setenv('COGNITRIX_SANDBOX_MCP_BRIDGE', '0')
    cmd_off, env_off = sw.inject_sandbox_mcp_bridge('claude', ['claude', '-p'], {}, bridge=bridge, host_reachable=True)
    assert cmd_off == 'claude -p'
    assert sw.MCP_BRIDGE_TOKEN_ENV not in env_off

    # Unset env -> enabled only when host_reachable=True.
    monkeypatch.delenv('COGNITRIX_SANDBOX_MCP_BRIDGE', raising=False)
    cmd_no, env_no = sw.inject_sandbox_mcp_bridge('claude', ['claude', '-p'], {}, bridge=bridge, host_reachable=False)
    assert cmd_no == 'claude -p' and sw.MCP_BRIDGE_TOKEN_ENV not in env_no
    cmd_yes, env_yes = sw.inject_sandbox_mcp_bridge('claude', ['claude', '-p'], {}, bridge=bridge, host_reachable=True)
    assert '--mcp-config' in cmd_yes and env_yes[sw.MCP_BRIDGE_TOKEN_ENV] == 'turn-secret-bearer'


def test_sandbox_hide_keys_preserves_bridge_no_proxy(tmp_path, monkeypatch):
    from cognitrix.computer.sandbox import client
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(kp, '_proxy', None)

    class Manager:
        def key_proxy_env(self, user_id, box=None):
            return kp.proxy_env('http://cognitrix:t@172.17.0.1:9999', '/bundle.pem', '/ca.pem')

    monkeypatch.setattr(client, 'get_manager', lambda: Manager())
    ws = sw.SandboxWork('u1', 'agent-1', box=object())
    out = ws.hide_keys({
        'ANTHROPIC_API_KEY': kp.HiddenValue('sk-ant-secret', ('api.anthropic.com',), 'ANTHROPIC_API_KEY'),
        'NO_PROXY': 'host.docker.internal',
        'no_proxy': 'host.docker.internal',
    })
    assert 'host.docker.internal' in out['NO_PROXY']
    assert '127.0.0.1' in out['NO_PROXY']
    assert 'host.docker.internal' in out['no_proxy']


def test_copilot_cli_and_opencode_in_sandbox(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, 'env_key', lambda p: '')
    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda p: '')
    monkeypatch.delenv('COPILOT_GITHUB_TOKEN', raising=False)

    assert 'copilot' in sw.SANDBOX_CLIS
    assert 'opencode' in sw.SANDBOX_CLIS

    # Without credentials, both report clear errors.
    with pytest.raises(ca.CodingAgentError, match='COPILOT_GITHUB_TOKEN'):
        sw.pick_cli('copilot-cli', 'u1')
    with pytest.raises(ca.CodingAgentError, match='OpenCode in the sandbox needs'):
        sw.pick_cli('opencode', 'u1')

    # Copilot via saved sandbox env token (and alias 'copilot-cli').
    sw.save_sandbox_env('u1', [{'name': 'COPILOT_GITHUB_TOKEN', 'value': 'gho_test_token'}])
    cop_env = sw.cli_env('copilot-cli', 'u1')
    assert 'COPILOT_GITHUB_TOKEN' in cop_env
    assert isinstance(cop_env['COPILOT_GITHUB_TOKEN'], kp.HiddenValue)
    assert cop_env['COPILOT_GITHUB_TOKEN'].hosts == sw.PROVIDER_HOSTS['github']
    assert sw.pick_cli('copilot-cli', 'u1') == 'copilot'
    assert sw.pick_cli('auto:copilot-cli', 'u1') == 'copilot'

    # OpenCode picks up OpenRouter / Anthropic / OpenAI / Google keys.
    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda p: 'or-key' if p == 'openrouter' else '')
    oc_env = sw.cli_env('opencode', 'u1')
    assert list(oc_env) == ['OPENROUTER_API_KEY']
    assert isinstance(oc_env['OPENROUTER_API_KEY'], kp.HiddenValue)
    assert oc_env['OPENROUTER_API_KEY'].hosts == ('openrouter.ai',)
    assert sw.pick_cli('opencode', 'u1') == 'opencode'


def test_agy_setup_only_sets_gemini_provider_when_key_present(tmp_path):
    settings_file = tmp_path / '.gemini' / 'antigravity-cli' / 'settings.json'
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(json.dumps({'modelProvider': 'google-oauth'}), encoding='utf-8')

    # Without GEMINI_API_KEY: native login settings untouched.
    res_no_key = subprocess.run(
        ['bash', '-c', sw.AGY_SANDBOX_SETUP],
        env={'HOME': str(tmp_path), 'PATH': os.environ['PATH']},
        check=True,
    )
    assert res_no_key.returncode == 0
    assert json.loads(settings_file.read_text())['modelProvider'] == 'google-oauth'

    # With GEMINI_API_KEY: sets modelProvider to "gemini".
    if subprocess.run(['which', 'jq'], capture_output=True).returncode == 0:
        subprocess.run(
            ['bash', '-c', sw.AGY_SANDBOX_SETUP],
            env={'HOME': str(tmp_path), 'PATH': os.environ['PATH'], 'GEMINI_API_KEY': 'g-test'},
            check=True,
        )
        assert json.loads(settings_file.read_text())['modelProvider'] == 'gemini'


def test_cognitrix_cli_env_passes_claude_and_codex_plan_tokens(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, 'env_key', lambda p: '')
    monkeypatch.setattr(
        saved_keys,
        'get_saved_key',
        lambda p: {'anthropic': 'sk-ant-api', 'openai': 'sk-openai-api', 'google': 'g-api'}.get(p, ''),
    )

    claude_tok = 'sk-ant-oat01-' + 'b' * 60 + 'Z9'
    sp.save('u1', 'claude', claude_tok)
    sp.store('u1', 'codex', json.dumps({
        'auth_mode': 'chatgpt',
        'tokens': {'access_token': 'acc-1', 'refresh_token': 'ref-1', 'account_id': 'acct-1'},
    }))

    env = sw.cognitrix_cli_env('u1')
    assert env[saved_keys.SANDBOX_CLI_MARKER] == '1'
    # Plan tokens present and competing API keys omitted.
    assert 'CLAUDE_CODE_OAUTH_TOKEN' in env
    assert isinstance(env['CLAUDE_CODE_OAUTH_TOKEN'], kp.PlanValue)
    assert 'ANTHROPIC_API_KEY' not in env
    codex_var = sp.plan_var('codex')
    assert codex_var in env and f'{codex_var}_ACCESS' in env and f'{codex_var}_REFRESH' in env
    assert 'OPENAI_API_KEY' not in env
    # Unrelated provider API keys still passed cleanly.
    assert 'GEMINI_API_KEY' in env and 'GOOGLE_API_KEY' in env

    # Zero-arg call stays backward compatible (API keys only).
    legacy = sw.cognitrix_cli_env()
    assert 'ANTHROPIC_API_KEY' in legacy and 'OPENAI_API_KEY' in legacy

    # SandboxWork.run wires Codex files_script + unset when running cognitrix CLI.
    ws = sw.SandboxWork('u1', 'agent-1', box=object())
    sent: dict = {}
    monkeypatch.setattr(ws, '_call', lambda method, path, body=None, **kw: sent.update(body) or {'ok': True})
    monkeypatch.setattr(ws, 'hide_keys', lambda e: {k: str(v) for k, v in e.items()})
    ws.run('cognitrix --version')
    assert 'CODEX_HOME=' in sent['command']
    assert sent['command'].startswith('unset ')
    assert 'ANTHROPIC_API_KEY' not in sent['env'] and 'OPENAI_API_KEY' not in sent['env']


# ---------------------------------------------------------------------------
# 4. Dockerfiles, Rust engine.rs, and self-hosted docs sanity checks
# ---------------------------------------------------------------------------

def test_dockerfiles_docs_and_rust_path_enrichment_present():
    sandbox_df = (ROOT / 'sandbox/desktop/Dockerfile').read_text(encoding='utf-8')
    assert '@github/copilot' in sandbox_df and 'opencode-ai' in sandbox_df

    cli_df = (ROOT / 'Dockerfile.cli').read_text(encoding='utf-8')
    for token in ('nodesource.com/setup_22.x', '@anthropic-ai/claude-code', '@openai/codex',
                  '@github/copilot', 'opencode-ai', 'antigravity.google/cli/install.sh'):
        assert token in cli_df

    doc = (ROOT / 'docs/self-hosted-cli-only.md').read_text(encoding='utf-8')
    for token in ('Decision 2B', 'COGNITRIX_ALLOW_HOST_CLIS', 'Dockerfile.cli',
                  'claude-code', 'codex', 'copilot-cli', 'opencode', 'antigravity-cli', 'DENY',
                  'allow_host_clis'):
        assert token in doc

    engine_rs = (ROOT / 'desktop/src-tauri/src/engine.rs').read_text(encoding='utf-8')
    for token in ('probe_login_shell_path', 'login_shell_probe_cmd', 'string join : -- $PATH',
                  'COGNITRIX_PATH_ENRICHED', 'LOGIN_SHELL_PATH_TIMEOUT', '.antigravity/bin',
                  '/opt/homebrew/bin', 'HKEY_LOCAL_MACHINE', 'HKEY_CURRENT_USER',
                  'expand_windows_env_vars', 'enriched_path'):
        assert token in engine_rs


# ---------------------------------------------------------------------------
# Audit regression tests: Findings 5, 11, 12
# ---------------------------------------------------------------------------

def test_bridge_allowed_host_entry_handles_ipv6_ipv4_and_hostnames():
    from cognitrix.providers.harness_bridge import _allowed_host_entry

    assert _allowed_host_entry('::1', 4321) == '[::1]:4321'
    assert _allowed_host_entry('[::1]', 4321) == '[::1]:4321'
    assert _allowed_host_entry('[::1]:8080', 4321) == '[::1]:8080'
    assert _allowed_host_entry('127.0.0.1', 4321) == '127.0.0.1:4321'
    assert _allowed_host_entry('127.0.0.1:9000', 4321) == '127.0.0.1:9000'
    assert _allowed_host_entry('host.docker.internal', 4321) == 'host.docker.internal:4321'
    assert _allowed_host_entry('host.docker.internal:9000', 4321) == 'host.docker.internal:9000'
    assert _allowed_host_entry('0.0.0.0', 4321) is None
    assert _allowed_host_entry('::', 4321) is None
    assert _allowed_host_entry('[::]', 4321) is None


def test_desktop_login_shell_probe_handles_fish_tcsh_and_skips_when_enriched(monkeypatch):
    assert desktop._login_shell_probe_cmd('/usr/bin/fish') == ['/usr/bin/fish', '-lc', 'string join : -- $PATH']
    assert desktop._login_shell_probe_cmd('/bin/tcsh') == ['/bin/sh', '-lc', 'printf %s "$PATH"']
    assert desktop._login_shell_probe_cmd('/bin/csh') == ['/bin/sh', '-lc', 'printf %s "$PATH"']
    assert desktop._login_shell_probe_cmd('/bin/zsh') == ['/bin/zsh', '-lc', 'printf %s "$PATH"']

    called = []
    monkeypatch.setattr(desktop, '_probe_login_shell_path', lambda *a, **kw: called.append(1) or '/bad/path')
    monkeypatch.setenv('PATH', '/already/enriched:/usr/bin')
    monkeypatch.setenv('COGNITRIX_PATH_ENRICHED', '1')
    assert desktop._enrich_path() == '/already/enriched:/usr/bin'
    assert called == []


def test_sandbox_work_run_merges_caller_and_bridge_no_proxy(monkeypatch):
    ws = sw.SandboxWork('u1', 'agent-1', box=object())
    sent: dict = {}
    monkeypatch.setattr(ws, '_call', lambda method, path, body=None, **kw: sent.update(body) or {'ok': True})
    monkeypatch.setattr(ws, 'hide_keys', lambda e: {k: str(v) for k, v in e.items()})
    monkeypatch.setattr(sw, 'sandbox_env', lambda _uid: {'NO_PROXY': 'saved.local'})
    monkeypatch.setenv(sw.SANDBOX_MCP_BRIDGE_ENV, '1')

    fake_bridge = SimpleNamespace(
        url='http://host.docker.internal:43210/mcp/tok',
        bearer_token='secret-bearer',
    )
    ws.run(
        'echo ok',
        env={'NO_PROXY': 'corp.internal,localhost', 'no_proxy': 'corp.internal'},
        mcp_bridge=fake_bridge,
    )
    np_upper = sent['env']['NO_PROXY'].split(',')
    np_lower = sent['env']['no_proxy'].split(',')
    assert 'saved.local' in np_upper
    assert 'corp.internal' in np_upper
    assert 'localhost' in np_upper
    assert 'host.docker.internal' in np_upper
    assert 'corp.internal' in np_lower
    assert 'host.docker.internal' in np_lower


def test_sandbox_mcp_bridge_jq_filters_are_valid_json_expressions(monkeypatch):
    import shlex
    import shutil

    monkeypatch.setenv(sw.SANDBOX_MCP_BRIDGE_ENV, '1')
    bridge = SimpleNamespace(
        url='http://172.17.0.1:41234/mcp/turn-path-tok',
        bearer_token='turn-secret-bearer',
    )
    auth_header = f'Bearer {bridge.bearer_token}'
    jq_bin = shutil.which('jq')

    for cli_key, argv in (
        ('claude', ['claude', '-p']),
        ('copilot-cli', ['copilot', '-s']),
        ('antigravity', ['agy', '--output-format', 'text']),
    ):
        cmd, _env = sw.inject_sandbox_mcp_bridge(cli_key, argv, {}, bridge=bridge)
        tokens = shlex.split(cmd)
        jq_idx = tokens.index('jq')
        # Locate the <jq filter> argument immediately following `--arg auth ...`.
        auth_idx = tokens.index('auth', jq_idx)
        jq_filter = tokens[auth_idx + 2]

        # Brace balance check catches extra/missing braces even when jq is absent.
        assert jq_filter.count('{') == jq_filter.count('}') == 4, (cli_key, jq_filter)
        assert jq_filter.startswith('{') and jq_filter.endswith('}'), (cli_key, jq_filter)

        # Structural JSON check by substituting $url and $auth jq variables.
        expected = sw.sandbox_mcp_config(cli_key, bridge.url, bridge.bearer_token)
        rendered = (
            jq_filter
            .replace('$url', json.dumps(bridge.url))
            .replace('$auth', json.dumps(auth_header))
        )
        assert json.loads(rendered) == expected

        # Validate with real jq when available: both -n mode and against {} / existing JSON.
        if jq_bin:
            res_null = subprocess.run(
                [jq_bin, '-n', '--arg', 'url', bridge.url, '--arg', 'auth', auth_header, jq_filter],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res_null.returncode == 0, f'{cli_key} jq -n failed: {res_null.stderr}'
            assert json.loads(res_null.stdout) == expected

            for sample_input in ('{}', '{"existing": true, "mcpServers": {"other": {"url": "http://x"}}}'):
                res_in = subprocess.run(
                    [jq_bin, '--arg', 'url', bridge.url, '--arg', 'auth', auth_header, jq_filter],
                    input=sample_input,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert res_in.returncode == 0, f'{cli_key} jq on {sample_input!r} failed: {res_in.stderr}'
                assert json.loads(res_in.stdout) == expected
