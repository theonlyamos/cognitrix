"""Tests for per-CLI mid-turn steering policies (cognitrix.providers.harness_steering)."""
from __future__ import annotations

import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

from cognitrix.providers.harness_steering import (
    AGY_CONCURRENT_STEER_MIN_VERSION,
    SteeringDecision,
    SteeringStrategy,
    acp_native_steer_method,
    acp_supports_native_steer,
    classify_leading_slash,
    clear_version_cache,
    detect_cli_version,
    has_active_subagent_calls,
    is_agy_concurrent_steer_supported,
    parse_semver_tuple,
    resolve_steering_policy,
)


@pytest.fixture(autouse=True)
def _reset_version_cache():
    clear_version_cache()
    yield
    clear_version_cache()


# --- SteeringStrategy & SteeringDecision -----------------------------------


def test_steering_strategy_values_and_decision_immutability():
    assert SteeringStrategy.CONCURRENT_PROMPT == 'concurrent_prompt'
    assert SteeringStrategy.CANCEL_AND_REPROMPT == 'cancel_and_reprompt'
    assert SteeringStrategy.NATIVE_STEER_RPC == 'native_steer_rpc'
    assert SteeringStrategy.STREAM_STDIN == 'stream_stdin'
    assert SteeringStrategy.DEFER_TO_NEXT_TURN == 'defer_to_next_turn'

    decision = SteeringDecision(SteeringStrategy.STREAM_STDIN)
    assert decision.reason == ''
    assert decision.client_composed is False
    assert decision.allow_while_tools_running is False
    with pytest.raises(AttributeError):
        decision.client_composed = True  # type: ignore[misc]


# --- Version parsing & Antigravity threshold --------------------------------


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('1.5.1', (1, 5, 1)),
        ('v1.5.0-rc1', (1, 5, 0)),
        ('V2.10.3-beta.1+build.9', (2, 10, 3)),
        ('antigravity-cli 1.5.2 (abc)', (1, 5, 2)),
        ('agy/v1.4.9', (1, 4, 9)),
        ('agy-1.5.0', (1, 5, 0)),
        ('Installed version 1.6.0.', (1, 6, 0)),
        ('line1\nVersion: 1.5.4\ncommit: deadbeef', (1, 5, 4)),
        ('1.5', None),
        ('192.168.1.1', None),
        ('1.5.0.1', None),
        ('', None),
        ('unknown', None),
        (None, None),
    ],
)
def test_parse_semver_tuple(raw, expected):
    assert parse_semver_tuple(raw) == expected


@pytest.mark.parametrize(
    ('version', 'supported'),
    [
        ('1.5.0', True),
        ('v1.5.0-rc1', True),
        ('1.5.1', True),
        ('antigravity-cli 1.10.0 (abc)', True),
        ('2.0.0', True),
        ('1.4.9', False),
        ('1.4.99', False),
        ('0.9.0', False),
        ('', False),
        ('unknown', False),
        (None, False),
    ],
)
def test_is_agy_concurrent_steer_supported(version, supported):
    assert AGY_CONCURRENT_STEER_MIN_VERSION == (1, 5, 0)
    assert is_agy_concurrent_steer_supported(version) is supported


# --- Cached CLI version detection -------------------------------------------


def _make_version_cli(
    path: Path,
    version_output: str,
    counter_file: Path,
    *,
    exit_code: int = 0,
    sleep_s: float = 0.0,
    to_stderr: bool = False,
) -> Path:
    script = path.with_suffix('.py')
    stream = 'sys.stderr' if to_stderr else 'sys.stdout'
    script.write_text(
        textwrap.dedent(
            f'''\
            import sys, time
            with open({str(counter_file)!r}, 'a') as fh:
                fh.write('call\\n')
            if {sleep_s!r} > 0:
                time.sleep({sleep_s!r})
            print({version_output!r}, file={stream})
            sys.exit({exit_code!r})
            '''
        )
    )
    if os.name == 'nt':
        launcher = path.with_suffix('.cmd')
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
        return launcher
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def test_detect_cli_version_caches_and_invalidates_on_mtime_change(tmp_path):
    counter = tmp_path / 'count.log'
    cli = _make_version_cli(tmp_path / 'fake-agy', 'antigravity-cli 1.5.1 (abc)', counter)

    assert detect_cli_version(str(cli)) == '1.5.1'
    assert detect_cli_version(str(cli)) == '1.5.1'
    assert len(counter.read_text().splitlines()) == 1

    # Simulate an in-place upgrade with a bumped mtime.
    _make_version_cli(tmp_path / 'fake-agy', 'antigravity-cli 1.6.0 (def)', counter)
    st = os.stat(cli)
    os.utime(cli, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    assert detect_cli_version(str(cli)) == '1.6.0'
    assert len(counter.read_text().splitlines()) == 2


def test_detect_cli_version_invalidates_when_symlink_repoints(tmp_path):
    if os.name == 'nt':
        pytest.skip('POSIX symlink test')
    counter = tmp_path / 'count.log'
    v1 = _make_version_cli(tmp_path / 'agy-v1', 'v1.4.2', counter)
    v2 = _make_version_cli(tmp_path / 'agy-v2', 'v1.5.3', counter)
    link = tmp_path / 'agy'
    os.symlink(v1, link)

    assert detect_cli_version(str(link)) == '1.4.2'
    assert detect_cli_version(str(link)) == '1.4.2'
    assert len(counter.read_text().splitlines()) == 1

    link.unlink()
    os.symlink(v2, link)
    assert detect_cli_version(str(link)) == '1.5.3'
    assert len(counter.read_text().splitlines()) == 2


def test_detect_cli_version_missing_failing_and_timeout(tmp_path):
    assert detect_cli_version('') is None
    assert detect_cli_version(str(tmp_path / 'does-not-exist')) is None

    counter = tmp_path / 'fail.log'
    bad = _make_version_cli(tmp_path / 'bad-agy', '1.5.0', counter, exit_code=1)
    assert detect_cli_version(str(bad)) is None
    # Non-zero exit is cached for that (realpath, mtime_ns) so we don't respawn constantly.
    assert detect_cli_version(str(bad)) is None
    assert len(counter.read_text().splitlines()) == 1

    slow_counter = tmp_path / 'slow.log'
    slow = _make_version_cli(tmp_path / 'slow-agy', '1.5.0', slow_counter, sleep_s=0.4)
    assert detect_cli_version(str(slow), timeout=0.05) is None
    # Timeouts are transient and must NOT poison the cache.
    assert detect_cli_version(str(slow), timeout=5.0) == '1.5.0'


def test_detect_cli_version_via_path_and_stderr(tmp_path, monkeypatch):
    counter = tmp_path / 'path.log'
    _make_version_cli(tmp_path / 'agy-test-bin', 'agy v1.7.2', counter, to_stderr=True)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ.get('PATH', ''))
    assert detect_cli_version('agy-test-bin') == '1.7.2'
    assert detect_cli_version('agy-test-bin') == '1.7.2'
    assert len(counter.read_text().splitlines()) == 1


def test_detect_cli_version_strips_pyinstaller_env_when_frozen(tmp_path, monkeypatch):
    import subprocess as _sp

    from cognitrix.providers import harness_steering

    fake_bin = tmp_path / ('codex-fake.cmd' if os.name == 'nt' else 'codex-fake')
    fake_bin.write_text('stub\n')
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ.get('PATH', ''))
    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/cognitrix-engine/_internal')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/usr/lib/host')
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)

    seen_envs: list[dict[str, str]] = []

    def fake_run(argv, **kwargs):
        seen_envs.append(kwargs.get('env') or {})
        return _sp.CompletedProcess(argv, 0, stdout=b'codex-cli 0.177.1\n', stderr=b'')

    monkeypatch.setattr(harness_steering.subprocess, 'run', fake_run)

    # Explicit path resolution
    assert detect_cli_version(str(fake_bin)) == '0.177.1'
    clear_version_cache()
    # Default PATH resolution
    assert detect_cli_version(fake_bin.name) == '0.177.1'

    assert len(seen_envs) == 2
    for env in seen_envs:
        assert env.get('LD_LIBRARY_PATH') == '/usr/lib/host'
        assert 'LD_LIBRARY_PATH_ORIG' not in env
        assert '_PYI_LINUX_PROCESS_NAME' not in env


# --- Slash-command vs filesystem path disambiguation ------------------------


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('/compact', 'slash_command'),
        ('/plan fix auth', 'slash_command'),
        ('/review', 'slash_command'),
        ('  /grill-me', 'slash_command'),
        ('/plugin:deploy prod', 'slash_command'),
        ('/my_skill\nwith body', 'slash_command'),
        ('/home/cognitrix/work/file.py', 'path'),
        ('/tmp/out.log', 'path'),
        ('/Users/amos/app.ts', 'path'),
        ('/home/cognitrix/work/file.py please inspect', 'path'),
        ('  /var/log/syslog', 'path'),
        ('/tmp', 'path'),
        ('/etc', 'path'),
        ('/home', 'path'),
        ('/var', 'path'),
        ('/usr', 'path'),
        ('/Users', 'path'),
        ('/opt', 'path'),
        ('/.env', 'path'),
        ('/README.md', 'path'),
        ('/archive.tar.gz', 'path'),
        ('/1.5.0', 'none'),
        ('', 'none'),
        ('   ', 'none'),
        ('please check /home/user/file.py', 'none'),
        ('fix tests', 'none'),
        ('/', 'none'),
        ('// inline comment', 'none'),
        ('/compact? what does that do', 'none'),
        ('/etc: check hosts', 'none'),
        ('/plan: fix auth', 'none'),
    ],
)
def test_classify_leading_slash(text, expected):
    assert classify_leading_slash(text) == expected


# --- ACP subagent detection -------------------------------------------------


def test_has_active_subagent_calls_detects_subagents_and_ignores_normal_tools():
    assert has_active_subagent_calls({}) is False
    assert has_active_subagent_calls(None) is False

    # Normal file / shell / search calls mentioning 'agent' or 'task' in paths must NOT false-positive.
    normal_calls = {
        'c1': {'kind': 'read', 'name': 'Read', 'title': 'Read /home/user/subagent.py', 'raw': {'path': '/home/user/agent.py'}},
        'c2': {'kind': 'execute', 'name': 'Bash', 'title': 'pytest tests/test_agent_task.py', 'raw': {'command': 'pytest tests/test_delegate.py'}},
        'c3': {'kind': 'search', 'name': 'Grep', 'title': 'Search subagent in repo', 'raw': {'pattern': 'subagent'}},
        'c4': {'kind': 'edit', 'name': 'Write', 'title': 'Edit delegate.py', 'raw': {'file_path': 'delegate.py'}},
        'c5': {'kind': 'other', 'name': 'Create_Task', 'title': 'Create project task', 'raw': {'title': 'Fix bug'}},
        'c6': {'kind': 'other', 'name': 'read_file', 'title': 'Read subagent.py', 'raw': {'path': 'subagent.py'}},
        'c7': {'kind': '', 'name': 'edit_file', 'title': 'Edit /app/delegate.py', 'raw': {'file_path': '/app/delegate.py'}},
    }
    assert has_active_subagent_calls(normal_calls) is False

    # Completed/failed subagent calls are not active.
    assert has_active_subagent_calls({
        'done1': {'kind': 'other', 'name': 'task', 'title': 'Task: explore', 'status': 'completed', 'raw': {}},
    }) is False

    # Active subagent detection via kind, name, title, or raw metadata.
    assert has_active_subagent_calls({
        's1': {'kind': 'subagent', 'name': 'worker', 'title': 'Analyze code', 'raw': {}},
    }) is True
    assert has_active_subagent_calls({
        's2': {'kind': 'other', 'name': 'task', 'title': 'Explore repository', 'raw': {'prompt': 'find callers'}},
    }) is True
    assert has_active_subagent_calls({
        's3': {'kind': 'other', 'name': 'invoke_subagent', 'title': 'Researcher', 'raw': {}},
    }) is True
    assert has_active_subagent_calls({
        's4': {'kind': '', 'name': '', 'title': 'Sub-agent: inspect tests', 'raw': {}},
    }) is True
    assert has_active_subagent_calls({
        's5': {'kind': 'other', 'name': 'delegate', 'title': 'Delegate build', 'raw': {}},
    }) is True
    assert has_active_subagent_calls({
        's6': {'kind': 'other', 'name': 'custom_tool', 'title': 'Working', 'raw': {'subagent_type': 'explore', 'prompt': 'scan'}},
    }) is True
    assert has_active_subagent_calls({
        's7': {'kind': 'other', 'name': 'copilot__agent', 'title': 'Running', 'raw': {'agent': 'code-review', 'prompt': 'review diff'}},
    }) is True
    # Mixed active calls: one normal read + one active subagent -> True.
    assert has_active_subagent_calls({
        **normal_calls,
        's8': {'kind': 'other', 'name': 'task', 'title': 'Task: check docs', 'raw': {}},
    }) is True


# --- ACP capability detection -----------------------------------------------


@pytest.mark.parametrize(
    ('caps', 'expected'),
    [
        (None, False),
        ({}, False),
        ({'steer': False, 'mcpCapabilities': {'http': True}}, False),
        ({'steer': True}, True),
        ({'_session/steer': True}, True),
        ({'sessionCapabilities': {'steer': True}}, True),
        ({'sessionCapabilities': {'steer': {}}}, True),
        ({'sessionCapabilities': {'_session/steer': {}}}, True),
        ({'sessionCapabilities': {'_session/steer': {'enabled': False}}}, False),
        ({'sessionCapabilities': {'_session/steer': {'enabled': True}}}, True),
        ({'agentCapabilities': {'_meta': {'fx': {'steer': True}}}}, True),
        ({'agentCapabilities': {'_meta': {'fx': {'steer': False}}}}, False),
        ({'_meta': {'steer': True}}, True),
        ({'agentCapabilities': {'extensions': ['_session/steer']}}, True),
        ({'experimental': {'session/steer': True}}, True),
        # ACP v2 'capabilities' and 'session' nesting (H9b)
        ({'capabilities': {'steer': True}}, True),
        ({'capabilities': {'session': {'steer': True}}}, True),
        ({'capabilities': {'session': {'_session/steer': {}}}}, True),
        ({'capabilities': {'session': {'steer': False}}}, False),
        ({'capabilities': {'_meta': {'fx': {'steer': True}}}}, True),
        ({'capabilities': {'extensions': ['_session/steer']}}, True),
        ({'session': {'steer': True}}, True),
    ],
)
def test_acp_supports_native_steer(caps, expected):
    assert acp_supports_native_steer(caps) is expected


@pytest.mark.parametrize(
    ('caps', 'expected'),
    [
        (None, 'session/steer'),
        ({}, 'session/steer'),
        ({'capabilities': {'steer': True}}, 'session/steer'),
        ({'capabilities': {'session': {'steer': True}}}, 'session/steer'),
        ({'capabilities': {'_session/steer': True}}, '_session/steer'),
        ({'capabilities': {'session': {'_session/steer': {}}}}, '_session/steer'),
        ({'agentCapabilities': {'extensions': ['_session/steer']}}, '_session/steer'),
        ({'capabilities': {'methods': ['_session/steer']}}, '_session/steer'),
        ({'capabilities': {'session/steer': True, '_session/steer': True}}, 'session/steer'),
        ({'capabilities': {'steer': True, '_session/steer': True}}, 'session/steer'),
        ({'_session/steer': {'enabled': False}}, 'session/steer'),
    ],
)
def test_acp_native_steer_method(caps, expected):
    assert acp_native_steer_method(caps) == expected


# --- Main policy resolver ---------------------------------------------------


def test_resolve_policy_antigravity():
    # agy >= 1.5.0: concurrent prompt even while tools/subagents run.
    d = resolve_steering_policy('antigravity-cli', version='1.5.0', has_active_tools=True, has_active_subagents=True)
    assert d.strategy == SteeringStrategy.CONCURRENT_PROMPT
    assert d.allow_while_tools_running is True
    assert d.client_composed is False

    # Alias support ('agy') with banner version string.
    d_alias = resolve_steering_policy('agy', version='antigravity-cli 1.5.2 (abc)', has_active_tools=True)
    assert d_alias.strategy == SteeringStrategy.CONCURRENT_PROMPT
    assert d_alias.allow_while_tools_running is True

    # agy < 1.5.0 or unknown version: cancel_and_reprompt only when idle between tools.
    d_old_idle = resolve_steering_policy('antigravity-cli', version='1.4.9', has_active_tools=False)
    assert d_old_idle.strategy == SteeringStrategy.CANCEL_AND_REPROMPT
    assert d_old_idle.allow_while_tools_running is False

    d_old_busy = resolve_steering_policy('antigravity-cli', version='1.4.9', has_active_tools=True)
    assert d_old_busy.strategy == SteeringStrategy.DEFER_TO_NEXT_TURN
    assert d_old_busy.allow_while_tools_running is False

    d_unknown_idle = resolve_steering_policy('antigravity-cli', version=None, has_active_tools=False)
    assert d_unknown_idle.strategy == SteeringStrategy.CANCEL_AND_REPROMPT

    d_unknown_busy = resolve_steering_policy('antigravity-cli', version=None, has_active_tools=True)
    assert d_unknown_busy.strategy == SteeringStrategy.DEFER_TO_NEXT_TURN


def test_resolve_policy_copilot():
    # Active subagents must be protected from session/cancel.
    d_sub = resolve_steering_policy('copilot-cli', has_active_subagents=True, has_active_tools=False)
    assert d_sub.strategy == SteeringStrategy.DEFER_TO_NEXT_TURN
    assert 'subagent' in d_sub.reason.lower()
    assert d_sub.allow_while_tools_running is False

    # Active regular tools wait before session/cancel.
    d_tools = resolve_steering_policy('copilot-cli', has_active_tools=True, has_active_subagents=False)
    assert d_tools.strategy == SteeringStrategy.DEFER_TO_NEXT_TURN
    assert d_tools.allow_while_tools_running is False

    # Idle between tools -> cancel_and_reprompt.
    d_idle = resolve_steering_policy('copilot-cli', has_active_tools=False, has_active_subagents=False)
    assert d_idle.strategy == SteeringStrategy.CANCEL_AND_REPROMPT
    assert d_idle.allow_while_tools_running is False


def test_resolve_policy_codex():
    d = resolve_steering_policy('codex', text='/compact', has_active_tools=True, has_active_subagents=True)
    assert d.strategy == SteeringStrategy.NATIVE_STEER_RPC
    assert d.allow_while_tools_running is True
    assert d.client_composed is False


def test_resolve_policy_claude_code():
    # Slash commands defer to next turn.
    d_cmd = resolve_steering_policy('claude-code', text='/plan refactor auth', has_active_tools=True)
    assert d_cmd.strategy == SteeringStrategy.DEFER_TO_NEXT_TURN
    assert d_cmd.client_composed is False
    assert d_cmd.allow_while_tools_running is False

    # Leading paths stream over stdin with client_composed=True.
    d_path = resolve_steering_policy('claude-code', text='/home/cognitrix/work/file.py fix line 10', has_active_tools=True)
    assert d_path.strategy == SteeringStrategy.STREAM_STDIN
    assert d_path.client_composed is True
    assert d_path.allow_while_tools_running is True

    # Bare root path like /tmp is also treated as a path, not a slash command.
    d_root = resolve_steering_policy('claude-code', text='/tmp check free space')
    assert d_root.strategy == SteeringStrategy.STREAM_STDIN
    assert d_root.client_composed is True

    # Normal text streams over stdin without client_composed.
    d_plain = resolve_steering_policy('claude-code', text='Use the release build.', has_active_tools=True)
    assert d_plain.strategy == SteeringStrategy.STREAM_STDIN
    assert d_plain.client_composed is False
    assert d_plain.allow_while_tools_running is True


def test_resolve_policy_opencode_and_custom_acp():
    # OpenCode without native steer capability -> cancel_and_reprompt when idle, defer when tools active.
    d_oc_idle = resolve_steering_policy('opencode', has_active_tools=False)
    assert d_oc_idle.strategy == SteeringStrategy.CANCEL_AND_REPROMPT
    assert d_oc_idle.allow_while_tools_running is False

    d_oc_busy = resolve_steering_policy('opencode', has_active_tools=True)
    assert d_oc_busy.strategy == SteeringStrategy.DEFER_TO_NEXT_TURN

    # OpenCode advertising native steer capability -> NATIVE_STEER_RPC.
    d_oc_native = resolve_steering_policy('opencode', has_active_tools=True, acp_capabilities={'steer': True})
    assert d_oc_native.strategy == SteeringStrategy.NATIVE_STEER_RPC
    assert d_oc_native.allow_while_tools_running is True

    # Generic acp:* agent with _session/steer or _meta.fx.steer -> NATIVE_STEER_RPC.
    d_kiro = resolve_steering_policy('acp:kiro', has_active_tools=True, acp_capabilities={'_session/steer': True})
    assert d_kiro.strategy == SteeringStrategy.NATIVE_STEER_RPC
    assert d_kiro.allow_while_tools_running is True

    d_fx = resolve_steering_policy('acp:fx', has_active_tools=True, acp_capabilities={'_meta': {'fx': {'steer': True}}})
    assert d_fx.strategy == SteeringStrategy.NATIVE_STEER_RPC
    assert d_fx.allow_while_tools_running is True

    # Generic acp:* agent without native steer -> classic cancel_and_reprompt between tools.
    d_custom_idle = resolve_steering_policy('acp:custom', has_active_tools=False, acp_capabilities={'mcpCapabilities': {'http': True}})
    assert d_custom_idle.strategy == SteeringStrategy.CANCEL_AND_REPROMPT
    assert d_custom_idle.allow_while_tools_running is False

    d_custom_busy = resolve_steering_policy('acp:custom', has_active_tools=True, acp_capabilities={})
    assert d_custom_busy.strategy == SteeringStrategy.DEFER_TO_NEXT_TURN


def test_resolve_policy_unknown_cli_defers():
    d = resolve_steering_policy('unknown-cli')
    assert d.strategy == SteeringStrategy.DEFER_TO_NEXT_TURN
    assert d.allow_while_tools_running is False
