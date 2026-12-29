"""Surface coverage tests across all 5 CLI harnesses:

- Parity between ``cognitrix.providers.harness.HARNESSES`` and
  ``cognitrix.common.coding_agents.CLIS`` (including ``opencode``).
- Backward compatibility of ``CodingAgentCLI.build_env`` and ``cli_env``.
- Verified strict tool-free policy in ``cognitrix.providers.harness_summary``.
"""

from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from cognitrix.common import coding_agents as ca
from cognitrix.common.process_security import HostProcessMode
from cognitrix.config import settings
from cognitrix.providers import harness
from cognitrix.providers import harness_summary as hs
from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel
from cognitrix.tools.misc import coding_agent
from cognitrix.tools.utils import (
    ToolExecutionContext,
    reset_execution_context,
    set_execution_context,
)

posix_only = pytest.mark.skipif(os.name == 'nt', reason='uses a POSIX script as a fake CLI')


# ── Coding Agent <-> Harness surface parity ─────────────────────────────

def test_all_five_harnesses_present_in_coding_agents():
    expected_pairs = {
        'claude-code': ('claude', 'claude'),
        'codex': ('codex', 'codex'),
        'copilot-cli': ('copilot', 'copilot'),
        'opencode': ('opencode', 'opencode'),
        'antigravity-cli': ('antigravity', 'agy'),
    }
    assert set(harness.HARNESSES) == set(expected_pairs)
    assert set(ca.CLIS) == {pair[0] for pair in expected_pairs.values()}
    assert set(ca.PREFERENCE) == set(ca.CLIS)
    assert ca.PREFERENCE[-1] == 'antigravity'

    for harness_key, (cli_key, program) in expected_pairs.items():
        assert harness.HARNESSES[harness_key].program == program
        assert ca.CLIS[cli_key].program == program


def test_coding_agent_cli_build_env_default_backward_compatible():
    custom = ca.CodingAgentCLI(
        key='custom',
        label='Custom',
        program='custom',
        install_hint='install custom',
        build=lambda mode, model: ['--mode', mode],
        mode_notes={'read_only': 'r', 'edit': 'e', 'full': 'f'},
    )
    assert custom.build_env is None
    for key in ('claude', 'codex', 'copilot', 'antigravity'):
        assert ca.CLIS[key].build_env is None
        for mode in ca.MODES:
            assert ca.cli_env(key, mode) == {}


def test_opencode_coding_agent_contract_and_risk():
    for alias in ('opencode', 'open code', 'opencode-cli', 'opencode_cli', 'opencode-ai'):
        assert ca.normalise_agent(alias) == 'opencode'
    assert ca.normalize_agent_limits({'clis': ['opencode-ai', 'Open Code', 'claude']}) == {
        'clis': ['opencode', 'claude'],
    }
    assert ca.build_argv('/bin/opencode', 'opencode', 'edit', None) == ['/bin/opencode', 'run', '--format', 'default']
    assert ca.build_argv('/bin/opencode', 'opencode', 'full', 'openai/gpt-6.2-sol') == [
        '/bin/opencode', 'run', '--format', 'default', '-m', 'openai/gpt-6.2-sol',
    ]

    ro = json.loads(ca.cli_env('opencode', 'read_only')['OPENCODE_CONFIG_CONTENT'])
    assert ro == {
        'permission': {
            '*': 'deny',
            'read': 'allow',
            'glob': 'allow',
            'grep': 'allow',
            'list': 'allow',
            'edit': 'deny',
            'bash': 'deny',
            'webfetch': 'deny',
            'external_directory': 'deny',
        },
    }
    edit = json.loads(ca.cli_env('opencode', 'edit')['OPENCODE_CONFIG_CONTENT'])
    assert edit == {
        'permission': {
            'edit': 'allow',
            'bash': 'deny',
            'webfetch': 'deny',
            'external_directory': 'deny',
        },
    }
    full = json.loads(ca.cli_env('opencode', 'full')['OPENCODE_CONFIG_CONTENT'])
    assert full == {'permission': {'*': 'allow'}}

    detector = DestructiveOpDetector()
    res = detector.analyze('Coding Agent', {'task': 'refactor parser', 'agent': 'opencode', 'mode': 'edit'})
    assert res.risk_level == RiskLevel.MEDIUM
    assert 'OpenCode' in res.details
    full_res = detector.analyze('Coding Agent', {'task': 'run migrations', 'agent': 'opencode', 'mode': 'full'})
    assert full_res.risk_level == RiskLevel.HIGH


@posix_only
@pytest.mark.parametrize('mode', ca.MODES)
async def test_coding_agent_tool_passes_opencode_env_for_every_mode(tmp_path, monkeypatch, mode):
    work = (tmp_path / 'work').resolve()
    work.mkdir()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    script = bin_dir / 'opencode'
    script.write_text(
        f'#!{sys.executable}\n'
        'import json, os, sys\n'
        'task = sys.stdin.read()\n'
        'print("PAYLOAD", json.dumps({"argv": sys.argv[1:], "stdin": task, "env": os.environ.get("OPENCODE_CONFIG_CONTENT")}))\n',
        encoding='utf-8',
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setattr(settings, 'tools_root', work)
    monkeypatch.setenv('PATH', str(bin_dir))
    monkeypatch.delenv('COGNITRIX_SANDBOX_SHELL', raising=False)
    for key in ca.CLIS:
        monkeypatch.delenv(f'COGNITRIX_{key.upper()}_PATH', raising=False)

    token = set_execution_context(ToolExecutionContext(
        user_id='u1',
        session_id=f'opencode-{mode}',
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
    ))
    try:
        out = (await coding_agent.run(
            task=f'check {mode}',
            agent='opencode',
            mode=mode,
            wait_seconds=20,
            approved=True,
        )).content
    finally:
        reset_execution_context(token)

    payload_line = next(line for line in out.splitlines() if line.startswith('PAYLOAD '))
    payload = json.loads(payload_line.removeprefix('PAYLOAD '))
    assert payload['argv'] == ['run', '--format', 'default']
    assert payload['stdin'] == f'check {mode}'
    assert payload['env'] == ca.cli_env('opencode', mode)['OPENCODE_CONFIG_CONTENT']


# ── Background summary audit & policy (harness_summary) ─────────────────

def test_background_summary_policy_partitions_all_harnesses():
    supported = hs.BACKGROUND_SUMMARY_HARNESSES
    excluded = set(hs.UNSAFE_SUMMARY_REASONS)

    assert supported == frozenset({'claude-code', 'opencode'})
    assert excluded == {'codex', 'copilot-cli', 'antigravity-cli'}
    assert supported.isdisjoint(excluded)
    assert supported | excluded == set(harness.HARNESSES)

    for key, reason in hs.UNSAFE_SUMMARY_REASONS.items():
        assert isinstance(reason, str) and len(reason.strip()) >= 30, f'weak reason for {key}'
        assert 'tool-free' in reason.lower()


def test_can_background_summarize_enforces_verified_allowlist(monkeypatch):
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    for key in ('claude-code', 'opencode'):
        ok, program = hs.can_background_summarize(key)
        assert ok is True and program == f'/fake/{key}'

    # Excluded harnesses (and aliases) must ALWAYS be refused with their audit reason.
    for key, canonical in (
        ('codex', 'codex'),
        ('copilot-cli', 'copilot-cli'),
        ('copilot', 'copilot-cli'),
        ('antigravity-cli', 'antigravity-cli'),
        ('antigravity', 'antigravity-cli'),
        ('agy', 'antigravity-cli'),
    ):
        ok, reason = hs.can_background_summarize(key)
        assert ok is False
        assert reason == hs.UNSAFE_SUMMARY_REASONS[canonical]

    # Unknown or empty providers are rejected cleanly.
    for unknown in ('', None, 'openai', 'unknown-cli'):
        ok, reason = hs.can_background_summarize(unknown)
        assert ok is False and 'does not support' in reason

    # HostProcessMode.DENY blocks even verified harnesses.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    ok, reason = hs.can_background_summarize('claude-code')
    assert ok is False and 'desktop app' in reason

    # Missing binary blocks verified harnesses.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness, 'find_program', lambda k: None)
    ok, reason = hs.can_background_summarize('opencode')
    assert ok is False and 'not installed' in reason


def test_build_background_summary_command_strict_flags_and_exclusions():
    claude = hs.build_background_summary_command(
        'claude-code', '/bin/claude', model='claude-haiku-5-5', cwd='/tmp/empty',
    )
    assert claude is not None
    argv, env = claude
    assert argv[:2] == ['/bin/claude', '-p']
    assert argv[argv.index('--output-format') + 1] == 'stream-json'
    assert '--verbose' in argv
    assert argv[argv.index('--permission-mode') + 1] == 'plan'
    assert argv[argv.index('--tools') + 1] == ''
    assert '--strict-mcp-config' in argv
    assert argv[argv.index('--setting-sources') + 1] == ''
    assert '--no-session-persistence' in argv
    assert '--disable-slash-commands' in argv
    assert argv[argv.index('--model') + 1] == 'claude-haiku-5-5'
    assert env == {}

    claude_no_model = hs.build_background_summary_command(
        'claude-code', '/bin/claude', model='', cwd='/tmp/empty',
    )
    assert claude_no_model is not None and '--model' not in claude_no_model[0]

    opencode = hs.build_background_summary_command(
        'opencode', '/bin/opencode', model='anthropic/claude-sonnet-5-6', cwd='/tmp/empty',
    )
    assert opencode is not None
    argv, env = opencode
    assert argv == ['/bin/opencode', 'run', '--format', 'json', '--pure', '--dir', '/tmp/empty', '-m', 'anthropic/claude-sonnet-5-6']
    perms = json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission']
    assert perms == {
        '*': 'deny',
        'edit': 'deny',
        'bash': 'deny',
        'webfetch': 'deny',
        'external_directory': 'deny',
    }

    opencode_no_model = hs.build_background_summary_command(
        'opencode', '/bin/opencode', model='', cwd='/tmp/empty',
    )
    assert opencode_no_model is not None and '-m' not in opencode_no_model[0]

    # Excluded harnesses must return None so callers fall back to API summarizer.
    for excluded in ('codex', 'copilot-cli', 'copilot', 'antigravity-cli', 'antigravity', 'agy'):
        assert hs.build_background_summary_command(excluded, '/bin/x', model='m', cwd='/tmp/empty') is None

    with pytest.raises(harness.HarnessError):
        hs.build_background_summary_command('openai', '/bin/x', model='m', cwd='/tmp/empty')


def test_summary_surface_matrix_covers_all_five_harnesses():
    matrix = hs.summary_surface_matrix()
    assert set(matrix) == set(harness.HARNESSES)

    # JSON serializable.
    roundtrip = json.loads(json.dumps(matrix))
    assert set(roundtrip) == set(harness.HARNESSES)

    for key, row in matrix.items():
        assert row['harness'] == key
        assert row['label'] == harness.HARNESSES[key].label
        assert row['program'] == harness.HARNESSES[key].program
        assert row['in_coding_agent'] is True
        assert row['coding_agent_key'] in ca.CLIS
        if key in hs.BACKGROUND_SUMMARY_HARNESSES:
            assert row['background_summary_supported'] is True
            assert row['tool_free_verified'] is True
            assert row['isolation_flags']
            assert row['reason'] == ''
        else:
            assert row['background_summary_supported'] is False
            assert row['tool_free_verified'] is False
            assert row['isolation_flags'] == []
            assert row['reason'] == hs.UNSAFE_SUMMARY_REASONS[key]

    # Returned lists are defensive copies.
    matrix['claude-code']['isolation_flags'].append('--mutated')
    assert '--mutated' not in hs.summary_surface_matrix()['claude-code']['isolation_flags']


# ── Custom acp:<id> surface parity (enabled / disabled / deleted) ───────

@pytest.fixture
def isolated_acp_settings(tmp_path, monkeypatch):
    """Isolate app_settings.json + secret_box workdir for custom ACP surface tests."""
    from cognitrix import app_settings
    from cognitrix.providers import acp_registry

    settings_path = tmp_path / 'app_settings.json'
    monkeypatch.setattr(app_settings, 'settings_file', lambda: settings_path)
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(settings, 'workdir', tmp_path)
    acp_registry.reset_registry_cache()
    yield settings_path
    monkeypatch.setattr(app_settings, '_cache', None)
    acp_registry.reset_registry_cache()


def _make_fake_bin(tmp_path, name: str, body: str | None = None):
    bin_dir = tmp_path / 'acp_bin'
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / name
    exe.write_text(body or f'#!{sys.executable}\nprint("ok")\n', encoding='utf-8')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return bin_dir, exe


@pytest.mark.asyncio
async def test_custom_acp_onboarding_engines_and_long_provider_lengths(
    isolated_acp_settings, tmp_path, monkeypatch,
):
    from types import SimpleNamespace

    from cognitrix.api.routes import onboarding
    from cognitrix.providers import acp_registry, chatgpt_plan
    from cognitrix.usage import harness_limits

    long_slug = 'kiro-' + ('x' * 59)  # 64-char slug -> 68-char 'acp:<slug>'
    bin_dir, _exe = _make_fake_bin(tmp_path, 'kiro-acp')
    monkeypatch.setenv('PATH', str(bin_dir))
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': False})
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    monkeypatch.setattr(harness_limits, 'blocking', lambda k, m: {'blocked': False, 'denied': False, 'back_at': None})

    spec = acp_registry.save_custom_harness({
        'id': long_slug,
        'label': 'Kiro Custom',
        'command': 'kiro-acp',
        'args': ['--acp'],
        'models': ['kiro-pro'],
        'enabled': True,
    })
    assert len(spec.provider_key) == 68

    # TeamChoice accepts 68-char acp:<slug>.
    choice = onboarding.TeamChoice(key='coder', provider=spec.provider_key, model='kiro-pro')
    assert choice.provider == spec.provider_key

    # GET /onboarding/team-plan Query param allows up to 80 chars.
    team_plan_route = next(r for r in onboarding.onboarding_api.routes if getattr(r, 'path', '') == '/onboarding/team-plan')
    prov_param = next(p for p in team_plan_route.dependant.query_params if p.name == 'provider')
    max_lens = [getattr(m, 'max_length', None) for m in getattr(prov_param.field_info, 'metadata', ())]
    assert 80 in max_lens or getattr(prov_param.field_info, 'max_length', None) == 80

    user = SimpleNamespace(id='u1', email='u1@example.com')
    engines, server_mode = await onboarding._engines(user, probe=False)
    assert server_mode is False
    by_id = {e['id']: e for e in engines}
    assert spec.provider_key in by_id
    assert by_id[spec.provider_key]['label'] == 'Kiro Custom'
    assert by_id[spec.provider_key]['installed'] is True

    # Disabled -> excluded from _engines and _provider_options.
    acp_registry.save_custom_harness({
        'id': long_slug, 'label': 'Kiro Custom', 'command': 'kiro-acp',
        'args': ['--acp'], 'models': ['kiro-pro'], 'enabled': False,
    })
    engines_disabled, _ = await onboarding._engines(user, probe=False)
    assert spec.provider_key not in {e['id'] for e in engines_disabled}
    assert spec.provider_key not in {o['id'] for o in onboarding._provider_options()}

    # Deleted -> still excluded.
    assert acp_registry.delete_custom_harness(long_slug) is True
    engines_deleted, _ = await onboarding._engines(user, probe=False)
    assert spec.provider_key not in {e['id'] for e in engines_deleted}


@pytest.mark.asyncio
async def test_custom_acp_arena_options_lifecycle(isolated_acp_settings, tmp_path, monkeypatch):
    from cognitrix.agents import access as agent_access
    from cognitrix.arena import service as arena_service
    from cognitrix.providers import acp_registry, catalog

    bin_dir, _exe = _make_fake_bin(tmp_path, 'arena-acp')
    monkeypatch.setenv('PATH', str(bin_dir))
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(arena_service, '_PRICING', True)

    async def _no_agents(_u):
        return []

    async def _no_default(_u):
        return None

    async def _empty_rules(_u):
        return {'blocked': [], 'only': []}

    monkeypatch.setattr(agent_access, 'visible_agents', _no_agents)
    monkeypatch.setattr(arena_service, '_default_agent', _no_default)
    monkeypatch.setattr(arena_service, '_rules', _empty_rules)
    monkeypatch.setattr(catalog, 'menu', lambda *_a, **_kw: [])

    spec = acp_registry.save_custom_harness({
        'id': 'arena-bot', 'label': 'Arena Bot', 'command': 'arena-acp',
        'models': ['bot-v1'], 'enabled': True,
    })
    opts = await arena_service.options('u1')
    clis = {c['provider']: c for c in opts['clis']}
    assert spec.provider_key in clis
    assert clis[spec.provider_key]['label'] == 'Arena Bot'
    assert clis[spec.provider_key]['available'] is True

    # Disabled -> excluded.
    acp_registry.save_custom_harness({
        'id': 'arena-bot', 'label': 'Arena Bot', 'command': 'arena-acp',
        'models': ['bot-v1'], 'enabled': False,
    })
    opts_dis = await arena_service.options('u1')
    assert spec.provider_key not in {c['provider'] for c in opts_dis['clis']}

    # Deleted -> excluded.
    assert acp_registry.delete_custom_harness('arena-bot') is True
    opts_del = await arena_service.options('u1')
    assert spec.provider_key not in {c['provider'] for c in opts_del['clis']}


def test_custom_acp_swarms_clean_providers_and_check_reachable(isolated_acp_settings, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.providers import acp_registry
    from cognitrix.swarms import service as swarms_service

    bin_dir, _exe = _make_fake_bin(tmp_path, 'swarm-acp')
    monkeypatch.setenv('PATH', str(bin_dir))
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    spec = acp_registry.save_custom_harness({
        'id': 'swarm-cli', 'label': 'Swarm CLI', 'command': 'swarm-acp',
        'models': ['s1'], 'enabled': True,
    })

    # _clean_providers allows API providers, built-in harnesses/aliases, and enabled acp:<id>.
    cleaned = swarms_service._clean_providers(['openai', 'codex', 'antigravity', spec.provider_key, 'CODEX'])
    assert cleaned == ['openai', 'codex', 'antigravity-cli', spec.provider_key]

    # _check_reachable checks cannot_run_here() for harnesses (passes when local & installed).
    lead_agent = SimpleNamespace(llm=SimpleNamespace(provider='anthropic', model='claude-sonnet-5-6'))
    swarms_service._check_reachable({'provider': spec.provider_key, 'model': 's1'}, lead_agent)

    # HostProcessMode.DENY makes cannot_run_here() non-empty -> raises ValueError.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    with pytest.raises(ValueError, match='desktop app'):
        swarms_service._check_reachable({'provider': spec.provider_key, 'model': 's1'}, lead_agent)

    # Disabled custom harness rejected by both _clean_providers and _check_reachable.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    acp_registry.save_custom_harness({
        'id': 'swarm-cli', 'label': 'Swarm CLI', 'command': 'swarm-acp',
        'models': ['s1'], 'enabled': False,
    })
    with pytest.raises(swarms_service.SwarmError):
        swarms_service._clean_providers([spec.provider_key])
    with pytest.raises(ValueError, match='no working key'):
        swarms_service._check_reachable({'provider': spec.provider_key, 'model': 's1'}, lead_agent)

    # Deleted custom harness rejected as well.
    assert acp_registry.delete_custom_harness('swarm-cli') is True
    with pytest.raises(swarms_service.SwarmError):
        swarms_service._clean_providers([spec.provider_key])


@pytest.mark.asyncio
async def test_custom_acp_providers_chat_options_label_and_deny_mode(
    isolated_acp_settings, tmp_path, monkeypatch,
):
    from types import SimpleNamespace

    from cognitrix.api.routes import onboarding, providers as providers_route
    from cognitrix.providers import acp_registry

    bin_dir, _exe = _make_fake_bin(tmp_path, 'chat-acp')
    monkeypatch.setenv('PATH', str(bin_dir))
    monkeypatch.setattr(onboarding, '_has_server_key', lambda p: p == 'openai')

    spec = acp_registry.save_custom_harness({
        'id': 'chat-cli', 'label': 'Chat ACP', 'command': 'chat-acp',
        'models': ['chat-m1'], 'enabled': True,
    })

    # TRUSTED_LOCAL: custom ACP appears with preserved label.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    res = await providers_route.chat_model_options(ctx=SimpleNamespace())
    by_id = {p['id']: p for p in res['providers']}
    assert 'openai' in by_id
    assert spec.provider_key in by_id
    assert by_id[spec.provider_key]['label'] == 'Chat ACP'
    assert by_id[spec.provider_key]['default_model'] == 'chat-m1'

    # HostProcessMode.DENY: all harnesses (built-in & custom) filtered out, API providers stay.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    res_deny = await providers_route.chat_model_options(ctx=SimpleNamespace())
    ids_deny = {p['id'] for p in res_deny['providers']}
    assert 'openai' in ids_deny
    assert spec.provider_key not in ids_deny
    assert not (ids_deny & set(harness.HARNESSES))

    # Disabled & deleted: excluded even under TRUSTED_LOCAL.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    acp_registry.save_custom_harness({
        'id': 'chat-cli', 'label': 'Chat ACP', 'command': 'chat-acp',
        'models': ['chat-m1'], 'enabled': False,
    })
    res_dis = await providers_route.chat_model_options(ctx=SimpleNamespace())
    assert spec.provider_key not in {p['id'] for p in res_dis['providers']}

    assert acp_registry.delete_custom_harness('chat-cli') is True
    res_del = await providers_route.chat_model_options(ctx=SimpleNamespace())
    assert spec.provider_key not in {p['id'] for p in res_del['providers']}


def test_side_parse_preferred_handles_acp_prefix():
    from cognitrix.providers import side

    assert side._parse_preferred('acp:kiro/my-model') == ('acp:kiro', 'my-model')
    assert side._parse_preferred('acp:kiro') == ('acp:kiro', '')
    assert side._parse_preferred('acp:kiro:my-model') == ('acp:kiro', 'my-model')
    assert side._parse_preferred('acp:kiro/org/model:v1') == ('acp:kiro', 'org/model:v1')
    assert side._parse_preferred('ACP:Kiro/Model-X') == ('acp:kiro', 'Model-X')
    assert side._parse_preferred('anthropic:claude-haiku-5-5') == ('anthropic', 'claude-haiku-5-5')
    assert side._parse_preferred('openai/gpt-5-mini') == ('openai', 'gpt-5-mini')


@posix_only
def test_custom_acp_cli_models_identity_and_auth_handshake(isolated_acp_settings, tmp_path, monkeypatch):
    from cognitrix.providers import acp_registry, cli_models

    # Fake ACP server script that records every JSON-RPC method called, supports
    # v1 (authenticate) or v2 (auth/login) depending on --v2 flag, and returns models.
    log_file = tmp_path / 'rpc_log.jsonl'
    script_body = (
        f'#!{sys.executable}\n'
        'import json, sys\n'
        'v2 = "--v2" in sys.argv\n'
        'log_path = sys.argv[sys.argv.index("--log") + 1]\n'
        'for raw in sys.stdin:\n'
        '    msg = json.loads(raw)\n'
        '    method = msg.get("method")\n'
        '    mid = msg.get("id")\n'
        '    with open(log_path, "a", encoding="utf-8") as fh:\n'
        '        fh.write(json.dumps({"method": method, "params": msg.get("params")}) + "\\n")\n'
        '    if method == "initialize":\n'
        '        res = {"protocolVersion": 2, "info": {"name": "fake"}, "capabilities": {"session": {"close": {}}}} if v2 else {"protocolVersion": 1, "agentInfo": {"name": "fake"}, "agentCapabilities": {"sessionCapabilities": {"close": {}}}}\n'
        '        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}), flush=True)\n'
        '    elif method in ("authenticate", "auth/login"):\n'
        '        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"authenticated": True}}), flush=True)\n'
        '    elif method == "session/new":\n'
        '        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1", "models": {"availableModels": [{"modelId": "kiro-1", "name": "Kiro One"}]}}}), flush=True)\n'
        '    elif method == "session/close":\n'
        '        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)\n'
    )
    bin_dir, _exe = _make_fake_bin(tmp_path, 'fake-acp-models', body=script_body)
    monkeypatch.setenv('PATH', str(bin_dir))

    spec = acp_registry.save_custom_harness({
        'id': 'kiro',
        'label': 'Kiro',
        'command': 'fake-acp-models',
        'args': ['--log', str(log_file)],
        'env': {'KIRO_SECRET': 'super-secret-value-123'},
        'auth_method': 'api-key',
        'enabled': True,
    })

    # 1. identity() includes hashed spec digest without leaking raw secrets, and changes on args/auth/env edits.
    id1, _ = cli_models.identity(spec.provider_key)
    assert 'super-secret-value-123' not in id1
    assert 'acp_spec:' in id1

    acp_registry.save_custom_harness({
        'id': 'kiro', 'label': 'Kiro', 'command': 'fake-acp-models',
        'args': ['--log', str(log_file), '--extra'],
        'env': {'KIRO_SECRET': 'super-secret-value-123'},
        'auth_method': 'api-key', 'enabled': True,
    })
    id_args_changed, _ = cli_models.identity(spec.provider_key)
    assert id_args_changed != id1

    acp_registry.save_custom_harness({
        'id': 'kiro', 'label': 'Kiro', 'command': 'fake-acp-models',
        'args': ['--log', str(log_file)],
        'env': {'KIRO_SECRET': 'rotated-secret-456'},
        'auth_method': 'api-key', 'enabled': True,
    })
    id_env_changed, _ = cli_models.identity(spec.provider_key)
    assert id_env_changed != id1
    assert 'rotated-secret-456' not in id_env_changed

    acp_registry.save_custom_harness({
        'id': 'kiro', 'label': 'Kiro', 'command': 'fake-acp-models',
        'args': ['--log', str(log_file)],
        'env': {'KIRO_SECRET': 'super-secret-value-123'},
        'auth_method': 'oauth', 'enabled': True,
    })
    id_auth_changed, _ = cli_models.identity(spec.provider_key)
    assert id_auth_changed != id1

    # 2. fetch() sends v1 `authenticate` after initialize and before session/new.
    ml_v1 = cli_models.fetch(spec.provider_key)
    assert list(ml_v1.models) == ['kiro-1']
    v1_calls = [json.loads(line) for line in log_file.read_text(encoding='utf-8').splitlines()]
    assert [c['method'] for c in v1_calls[:3]] == ['initialize', 'authenticate', 'session/new']
    assert v1_calls[1]['params'] == {'methodId': 'oauth'}

    # 3. fetch() sends v2 `auth/login` when agent responds with ACP v2 shape.
    log_file.unlink()
    acp_registry.save_custom_harness({
        'id': 'kiro', 'label': 'Kiro', 'command': 'fake-acp-models',
        'args': ['--v2', '--log', str(log_file)],
        'env': {}, 'auth_method': 'token-v2', 'enabled': True,
    })
    ml_v2 = cli_models.fetch(spec.provider_key)
    assert list(ml_v2.models) == ['kiro-1']
    v2_calls = [json.loads(line) for line in log_file.read_text(encoding='utf-8').splitlines()]
    assert [c['method'] for c in v2_calls[:3]] == ['initialize', 'auth/login', 'session/new']
    assert v2_calls[1]['params'] == {'methodId': 'token-v2'}

    # 4. Disabled and deleted harnesses raise NotListed.
    acp_registry.save_custom_harness({
        'id': 'kiro', 'label': 'Kiro', 'command': 'fake-acp-models',
        'args': [], 'enabled': False,
    })
    with pytest.raises(cli_models.NotListed):
        cli_models.fetch(spec.provider_key)

    assert acp_registry.delete_custom_harness('kiro') is True
    with pytest.raises(cli_models.NotListed):
        cli_models.fetch(spec.provider_key)


def test_custom_acp_app_settings_ai_provider_lifecycle(isolated_acp_settings):
    from cognitrix import app_settings
    from cognitrix.providers import acp_registry

    spec = acp_registry.save_custom_harness({
        'id': 'kiro', 'label': 'Kiro ACP', 'command': 'kiro-acp', 'enabled': True,
    })

    # _CLI_PROVIDERS stays intact (built-in 5 CLIs).
    assert {k for k, _ in app_settings._CLI_PROVIDERS} == set(harness.HARNESSES)

    # Enabled custom ACP appears in describe('models') and is accepted by set_many().
    row = next(s for g in app_settings.describe('models') for s in g['settings'] if s['name'] == 'AI_PROVIDER')
    opt_map = {o['value']: o['label'] for o in row['options']}
    assert opt_map.get(spec.provider_key) == 'Kiro ACP'
    app_settings.set_many({'AI_PROVIDER': spec.provider_key})
    assert app_settings.get('AI_PROVIDER') == spec.provider_key

    # Disabled -> disappears from options and rejected by set_many().
    acp_registry.save_custom_harness({
        'id': 'kiro', 'label': 'Kiro ACP', 'command': 'kiro-acp', 'enabled': False,
    })
    row_dis = next(s for g in app_settings.describe('models') for s in g['settings'] if s['name'] == 'AI_PROVIDER')
    assert spec.provider_key not in {o['value'] for o in row_dis['options']}
    with pytest.raises(ValueError, match='pick one of the choices'):
        app_settings.set_many({'AI_PROVIDER': spec.provider_key})

    # Deleted -> still absent and rejected.
    assert acp_registry.delete_custom_harness('kiro') is True
    row_del = next(s for g in app_settings.describe('models') for s in g['settings'] if s['name'] == 'AI_PROVIDER')
    assert spec.provider_key not in {o['value'] for o in row_del['options']}
    with pytest.raises(ValueError, match='pick one of the choices'):
        app_settings.set_many({'AI_PROVIDER': spec.provider_key})


@pytest.mark.asyncio
async def test_custom_acp_usage_routes_and_harness_limits_fallbacks(
    isolated_acp_settings, tmp_path, monkeypatch,
):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from cognitrix.api.routes import onboarding, usage as usage_route
    from cognitrix.providers import acp_registry
    from cognitrix.usage import harness_limits

    long_slug = 'custom-' + ('z' * 57)  # 64-char slug -> 68-char provider key
    bin_dir, _exe = _make_fake_bin(tmp_path, 'usage-acp')
    monkeypatch.setenv('PATH', str(bin_dir))
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(onboarding, '_has_server_key', lambda _p: False)
    monkeypatch.setattr(harness_limits, 'snapshot', lambda: {'clis': []})
    monkeypatch.setattr(harness_limits, 'blocking', lambda _k, _m: {'blocked': False, 'back_at': None, 'window': ''})

    spec = acp_registry.save_custom_harness({
        'id': long_slug, 'label': 'Usage ACP', 'command': 'usage-acp',
        'models': ['u-model-1'], 'enabled': True,
    })

    # HoldBody and /harness-limits/fallbacks query accept 68-char acp:<slug>.
    hb = usage_route.HoldBody(
        session_id='s1', turn=0, expected='hello', provider=spec.provider_key, model='u-model-1',
    )
    assert hb.provider == spec.provider_key

    fb_route = next(r for r in usage_route.usage_api.routes if getattr(r, 'path', '') == '/usage/harness-limits/fallbacks')
    prov_param = next(p for p in fb_route.dependant.query_params if p.name == 'provider')
    max_lens = [getattr(m, 'max_length', None) for m in getattr(prov_param.field_info, 'metadata', ())]
    assert 80 in max_lens or getattr(prov_param.field_info, 'max_length', None) == 80

    # harness_limits.fallbacks() lists enabled installed custom ACP when asking for another CLI.
    fb_for_claude = harness_limits.fallbacks('claude-code', 'sonnet', owner_id='u1')
    assert any(p['provider'] == spec.provider_key and p['label'] == 'Usage ACP' for p in fb_for_claude['plans'])

    # Route /usage/harness-limits/fallbacks accepts enabled custom ACP as source provider.
    ctx = SimpleNamespace(user=SimpleNamespace(id='u1', email='u1@example.com'))
    res = await usage_route.get_harness_fallbacks(provider=spec.provider_key, model='u-model-1', ctx=ctx)
    assert isinstance(res, dict) and 'plans' in res

    # HostProcessMode.DENY rejects custom ACP on the route.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    with pytest.raises(HTTPException) as exc_deny:
        await usage_route.get_harness_fallbacks(provider=spec.provider_key, model='u-model-1', ctx=ctx)
    assert exc_deny.value.status_code == 404

    # Disabled -> excluded from fallbacks() and 404 on route.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    acp_registry.save_custom_harness({
        'id': long_slug, 'label': 'Usage ACP', 'command': 'usage-acp',
        'models': ['u-model-1'], 'enabled': False,
    })
    fb_dis = harness_limits.fallbacks('claude-code', 'sonnet', owner_id='u1')
    assert not any(p['provider'] == spec.provider_key for p in fb_dis['plans'])
    with pytest.raises(HTTPException) as exc_dis:
        await usage_route.get_harness_fallbacks(provider=spec.provider_key, model='u-model-1', ctx=ctx)
    assert exc_dis.value.status_code == 404

    # Deleted -> still excluded and 404.
    assert acp_registry.delete_custom_harness(long_slug) is True
    fb_del = harness_limits.fallbacks('claude-code', 'sonnet', owner_id='u1')
    assert not any(p['provider'] == spec.provider_key for p in fb_del['plans'])
    with pytest.raises(HTTPException) as exc_del:
        await usage_route.get_harness_fallbacks(provider=spec.provider_key, model='u-model-1', ctx=ctx)
    assert exc_del.value.status_code == 404
