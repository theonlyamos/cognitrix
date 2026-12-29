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
