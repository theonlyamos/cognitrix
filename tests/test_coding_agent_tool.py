"""The Coding Agent tool: handing work to Claude Code / Codex / Copilot CLI in
the background, the approval rule, argv per CLI and mode, and the risk card."""

import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from cognitrix.common import coding_agents as ca
from cognitrix.common import shell as sh
from cognitrix.common.process_security import HostProcessMode
from cognitrix.config import settings
from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel
from cognitrix.tools.misc import bash_output, coding_agent, kill_shell
from cognitrix.tools.utils import (
    ToolExecutionContext,
    reset_execution_context,
    set_execution_context,
)

posix_only = pytest.mark.skipif(os.name == 'nt', reason='uses a POSIX script as a fake CLI')

# A stand-in for a coding agent CLI: prints its arguments and the task it got
# on stdin, then writes a file, like an agent making an edit.
FAKE_CLI = f"""#!{sys.executable}
import os, sys, time
args = sys.argv[1:]
task = sys.stdin.read()
print('ARGS', ' '.join(args))
print('TASK', task)
if os.environ.get('OPENCODE_CONFIG_CONTENT'):
    print('OPENCODE_ENV', os.environ['OPENCODE_CONFIG_CONTENT'])
sys.stdout.flush()
if 'slow' in task:
    time.sleep(30)
open('made_by_agent.txt', 'w').write('hi')
"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    work = tmp_path / 'work'
    (work / 'sub').mkdir(parents=True)
    monkeypatch.setattr(settings, 'tools_root', work.resolve())
    monkeypatch.delenv('COGNITRIX_SANDBOX_SHELL', raising=False)
    for key in ca.CLIS:
        monkeypatch.delenv(f'COGNITRIX_{key.upper()}_PATH', raising=False)
    return work.resolve()


@pytest.fixture
def fake_bin(tmp_path, monkeypatch):
    """A PATH holding only the fake CLIs we create."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    monkeypatch.setenv('PATH', str(bin_dir))

    def add(name: str) -> Path:
        path = bin_dir / name
        path.write_text(FAKE_CLI, encoding='utf-8')
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return path
    return add


@pytest.fixture
def local(request):
    token = set_execution_context(ToolExecutionContext(
        user_id='u1', session_id=request.node.name, host_process_mode=HostProcessMode.TRUSTED_LOCAL,
    ))
    yield
    reset_execution_context(token)


async def run(tool, **kwargs) -> str:
    return (await tool.run(**kwargs)).content


# ── argv, names and risk ────────────────────────────────────────────────

def test_argv_per_cli_and_mode():
    assert ca.build_argv('claude', 'claude', 'edit', None) == [
        'claude', '-p', '--output-format', 'text', '--permission-mode', 'acceptEdits',
    ]
    assert ca.build_argv('claude', 'claude', 'read_only', 'sonnet')[-2:] == ['--model', 'sonnet']
    assert 'plan' in ca.build_argv('claude', 'claude', 'read_only', None)
    assert 'bypassPermissions' in ca.build_argv('claude', 'claude', 'full', None)
    codex = ca.build_argv('codex', 'codex', 'edit', 'gpt-5.5')
    assert codex[:2] == ['codex', 'exec'] and codex[-1] == '-'
    assert codex[codex.index('--sandbox') + 1] == 'workspace-write'
    assert 'read-only' in ca.build_argv('codex', 'codex', 'read_only', None)
    assert ca.build_argv('opencode', 'opencode', 'read_only', None) == ['opencode', 'run', '--format', 'default']
    assert ca.build_argv('opencode', 'opencode', 'edit', 'anthropic/claude-sonnet-5-6') == [
        'opencode', 'run', '--format', 'default', '-m', 'anthropic/claude-sonnet-5-6',
    ]
    assert ca.cli_env('claude', 'edit') == {}
    ro_env = json.loads(ca.cli_env('opencode', 'read_only')['OPENCODE_CONFIG_CONTENT'])['permission']
    assert ro_env == {
        '*': 'deny', 'read': 'allow', 'glob': 'allow', 'grep': 'allow', 'list': 'allow',
        'edit': 'deny', 'bash': 'deny', 'webfetch': 'deny', 'external_directory': 'deny',
    }
    edit_env = json.loads(ca.cli_env('opencode', 'edit')['OPENCODE_CONFIG_CONTENT'])['permission']
    assert edit_env == {'edit': 'allow', 'bash': 'deny', 'webfetch': 'deny', 'external_directory': 'deny'}
    full_env = json.loads(ca.cli_env('opencode', 'full')['OPENCODE_CONFIG_CONTENT'])['permission']
    assert full_env == {'*': 'allow'}

def test_gemini_cli_is_gone():
    assert 'gemini' not in ca.CLIS
    with pytest.raises(ca.CodingAgentError, match='no longer supported'):
        ca.normalise_agent('gemini')
    # An agent that listed it keeps the others.
    assert ca.normalize_agent_limits({'clis': ['codex', 'gemini-cli']})['clis'] == ['codex']


def test_names_modes_and_models():
    assert ca.normalise_agent('Claude Code') == 'claude'
    assert ca.normalise_agent(None) == 'auto'
    assert ca.normalise_agent('codex-cli') == 'codex'
    for alias in ('opencode', 'open code', 'opencode-cli', 'opencode_cli', 'opencode-ai'):
        assert ca.normalise_agent(alias) == 'opencode'
    with pytest.raises(ca.CodingAgentError):
        ca.normalise_agent('cursor')
    assert ca.normalise_mode('read-only') == 'read_only'
    assert ca.normalise_mode(None) == 'edit'
    with pytest.raises(ca.CodingAgentError):
        ca.normalise_mode('yolo')
    assert ca.validate_model('claude-sonnet-5-5[1m]') == 'claude-sonnet-5-5[1m]'
    for bad in ('a b', '--dangerously-skip-permissions', 'x;rm -rf /', '"q"'):
        with pytest.raises(ca.CodingAgentError):
            ca.validate_model(bad)


def test_risk_always_asks_except_listing():
    detector = DestructiveOpDetector()
    edit = detector.analyze('Coding Agent', {'task': 'fix the tests', 'agent': 'codex'})
    assert edit.risk_level == RiskLevel.MEDIUM
    assert 'Codex' in edit.details and 'fix the tests' in edit.details
    full = detector.analyze('Coding Agent', {'task': 'x', 'mode': 'full'})
    assert full.risk_level == RiskLevel.HIGH
    listing = detector.analyze('Coding Agent', {'task': '', 'agent': 'list'})
    assert listing.risk_level == RiskLevel.LOW


# ── the tool ────────────────────────────────────────────────────────────

@posix_only
async def test_list_shows_installed(root, fake_bin, local):
    fake_bin('codex')
    out = await run(coding_agent, task='', agent='list')
    assert 'codex (Codex): installed' in out
    assert 'claude (Claude Code): not installed' in out
    assert 'opencode (OpenCode): not installed' in out


@posix_only
async def test_opencode_forwards_permission_env_and_stdin(root, fake_bin, local):
    fake_bin('opencode')
    out = await run(
        coding_agent,
        task='inspect files',
        agent='opencode',
        mode='read_only',
        model='anthropic/claude-sonnet-5-6',
        wait_seconds=20,
        approved=True,
    )
    assert 'OpenCode is working in' in out
    assert 'ARGS run --format default -m anthropic/claude-sonnet-5-6' in out
    assert 'TASK inspect files' in out
    env_line = next(line for line in out.splitlines() if line.startswith('OPENCODE_ENV '))
    cfg = json.loads(env_line.removeprefix('OPENCODE_ENV '))
    assert cfg['permission']['*'] == 'deny'
    assert cfg['permission']['read'] == 'allow'
    assert cfg['permission']['bash'] == 'deny'


async def test_refused_without_person_approval(root, local):
    out = await run(coding_agent, task='do it', agent='claude')
    assert 'only runs after the user approves' in out


@posix_only
async def test_nothing_installed(root, fake_bin, local):
    out = await run(coding_agent, task='do it', approved=True)
    assert 'No coding agent CLI is installed' in out


@posix_only
async def test_runs_with_task_on_stdin_and_reports_changes(root, fake_bin, local):
    fake_bin('claude')
    task = 'Add a file; then say "done" & exit $HOME'
    out = await run(coding_agent, task=task, working_dir='sub', wait_seconds=20, approved=True)
    assert 'Claude Code is working in' in out
    assert 'ARGS -p --output-format text --permission-mode acceptEdits' in out
    # The task arrives verbatim on stdin, not through a shell.
    assert f'TASK {task}' in out
    assert 'Claude Code finished after' in out
    assert (root / 'sub' / 'made_by_agent.txt').exists()


@posix_only
async def test_auto_prefers_claude_then_codex(root, fake_bin, local):
    fake_bin('codex')
    fake_bin('copilot')
    out = await run(coding_agent, task='hello', mode='read_only', wait_seconds=20, approved=True)
    assert 'Codex is working' in out
    assert '--sandbox read-only' in out


@posix_only
async def test_background_read_and_kill(root, fake_bin, local):
    fake_bin('claude')
    out = await run(coding_agent, task='slow job', approved=True)
    shell_id = out.split(' as ', 1)[1].split(' ', 1)[0]
    assert shell_id.startswith('shell_')
    deadline = time.monotonic() + 10
    seen = out
    while 'TASK slow job' not in seen and time.monotonic() < deadline:
        seen += await run(bash_output, shell_id=shell_id)
        time.sleep(0.2)
    assert 'TASK slow job' in seen
    assert (await run(bash_output, shell_id=shell_id)).startswith(f'[{shell_id}: running]')
    stopped = await run(kill_shell, shell_id=shell_id)
    assert 'Stopped' in stopped


@posix_only
async def test_time_limit_stops_the_job(root, fake_bin, local, monkeypatch):
    fake_bin('claude')
    monkeypatch.setattr(ca, 'time_limit', lambda: 1)
    out = await run(coding_agent, task='slow job', wait_seconds=15, approved=True)
    assert 'stopped after reaching its time limit' in out


async def test_working_dir_must_stay_inside(root, local, monkeypatch):
    monkeypatch.setenv('COGNITRIX_SANDBOX_SHELL', '1')
    out = await run(coding_agent, task='x', working_dir='/', approved=True)
    assert 'outside the working folder' in out


async def test_shared_server_refuses(root):
    token = set_execution_context(ToolExecutionContext(
        user_id='u1', session_id='s', host_process_mode=HostProcessMode.DENY,
    ))
    try:
        out = await run(coding_agent, task='x', approved=True)
    finally:
        reset_execution_context(token)
    assert out.startswith('Error')


def test_changed_files_in_git_repo(tmp_path):
    import subprocess
    if not sh.shutil.which('git'):
        pytest.skip('git not installed')
    subprocess.run(['git', 'init', '-q'], cwd=tmp_path, check=True)
    assert 'clean' in ca.changed_files(tmp_path)
    (tmp_path / 'new.py').write_text('x', encoding='utf-8')
    assert '?? new.py' in ca.changed_files(tmp_path)
    assert ca.changed_files(tmp_path / 'nope') == ''


@posix_only
def test_time_limit_stops_children_left_running(tmp_path):
    # The leader exits at once but leaves a child running in its group.
    shell = sh.start_background(
        ['/bin/sh', '-c', 'sleep 30 & echo $!'], owner='u-orphans', command='orphan',
        cwd=tmp_path, max_seconds=3,
    )
    started = time.monotonic()
    assert sh.wait_background(shell, 5)
    time.sleep(0.3)
    child = int(sh.read_background(shell).splitlines()[-1])
    # Still alive before the limit (only checkable while well inside it: a
    # slow runner can take a second just to start the shell).
    if time.monotonic() - started < 2:
        os.kill(child, 0)
    deadline = time.monotonic() + 8
    alive = True
    while alive and time.monotonic() < deadline:
        time.sleep(0.2)
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            alive = False
    assert not alive


@posix_only
def test_watchdog_retired_when_job_finishes(tmp_path):
    shell = sh.start_background(
        ['/bin/sh', '-c', 'echo hi'], owner='u-retire', command='quick',
        cwd=tmp_path, max_seconds=3600,
    )
    assert sh.wait_background(shell, 5)
    shell.reader.join(timeout=10)
    shell.watchdog.join(timeout=5)
    assert not shell.watchdog.is_alive()


# ── Antigravity, OpenCode sandbox rejection, and apply_agent_limits ─────

def test_antigravity_aliases_argv_and_risk():
    for alias in ('antigravity', 'antigravity-cli', 'agy'):
        assert ca.normalise_agent(alias) == 'antigravity'

    assert ca.build_argv('agy', 'antigravity', 'read_only', None) == [
        'agy', '--output-format', 'text', '--mode', 'plan',
    ]
    assert ca.build_argv('agy', 'antigravity', 'edit', 'gemini-4-neon') == [
        'agy', '--output-format', 'text', '--mode', 'accept-edits', '--model', 'gemini-4-neon',
    ]
    assert ca.build_argv('agy', 'antigravity', 'full', 'gemini-4-neon') == [
        'agy', '--output-format', 'text', '--dangerously-skip-permissions', '--model', 'gemini-4-neon',
    ]
    assert ca.cli_env('antigravity', 'edit') == {}

    detector = DestructiveOpDetector()
    edit_res = detector.analyze('Coding Agent', {'task': 'audit routes', 'agent': 'agy', 'mode': 'edit'})
    assert edit_res.risk_level == RiskLevel.MEDIUM
    assert 'Antigravity' in edit_res.details
    full_res = detector.analyze('Coding Agent', {'task': 'deploy', 'agent': 'antigravity', 'mode': 'full'})
    assert full_res.risk_level == RiskLevel.HIGH


@posix_only
async def test_antigravity_tool_runs_agy_with_stdin(root, fake_bin, local):
    fake_bin('agy')
    out = await run(
        coding_agent,
        task='check antigravity run',
        agent='agy',
        mode='read_only',
        model='gemini-4-neon',
        wait_seconds=20,
        approved=True,
    )
    assert 'Antigravity CLI is working in' in out
    assert 'ARGS --output-format text --mode plan --model gemini-4-neon' in out
    assert 'TASK check antigravity run' in out


def test_opencode_supported_in_sandbox(monkeypatch):
    from types import SimpleNamespace

    from cognitrix.common import sandbox_work as sw
    from cognitrix.providers import saved_keys
    from cognitrix.tools import sandbox_work as sbw

    monkeypatch.setattr(saved_keys, 'env_key', lambda provider: '')
    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda provider: '')

    assert 'opencode' in sw.SANDBOX_CLIS
    with pytest.raises(ca.CodingAgentError, match='OpenCode in the sandbox needs'):
        sw.pick_cli('opencode', user_id='u1')

    fake_ws = SimpleNamespace(user_id='u1')
    err = sbw.sb_coding_agent(fake_ws, 'opencode', 'edit', None, 'fix bug', None, 0)
    assert 'Error:' in err and 'OpenCode in the sandbox needs' in err


def test_apply_agent_limits_scoped_to_opencode():
    limits = {'clis': ['opencode'], 'max_mode': 'edit'}

    # Explicit opencode passes; auto narrows to auto:opencode.
    assert ca.apply_agent_limits('opencode', 'read_only', limits) == 'opencode'
    assert ca.apply_agent_limits('opencode', 'edit', limits) == 'opencode'
    assert ca.apply_agent_limits('auto', 'edit', limits) == 'auto:opencode'
    assert ca.apply_agent_limits('list', 'edit', limits) == 'list'

    # Other CLIs (claude, codex, antigravity) are rejected with OpenCode named.
    for other in ('claude', 'codex', 'copilot', 'antigravity'):
        with pytest.raises(ca.CodingAgentError, match='OpenCode'):
            ca.apply_agent_limits(other, 'edit', limits)

    # Exceeding max_mode is rejected even for opencode.
    with pytest.raises(ca.CodingAgentError, match="mode 'edit' at most"):
        ca.apply_agent_limits('opencode', 'full', limits)
