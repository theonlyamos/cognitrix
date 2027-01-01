"""Windows code-page regressions.

On Windows a redirected stdout (desktop engine, Celery worker log, uvicorn under
a service) encodes as cp1252. Printing the "⚠️ Risk detected" status line for a
risky tool call raised "'charmap' codec can't encode characters", and the tool
call (e.g. create_agent) failed with that as its result.
"""

import io
import subprocess
import sys

import pytest

from cognitrix.common import encoding, safe_exec
from cognitrix.common.process_security import HostProcessMode
from cognitrix.models import Agent
from cognitrix.models.tool import Tool
from cognitrix.providers.base import LLM
from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel
from cognitrix.tools.resilient_tool_wrapper import ToolResult


class _LockedCp1252(io.TextIOWrapper):
    """A strict cp1252 stream that can't be switched to UTF-8: the worst case."""

    reconfigure = None


def _cp1252_stream():
    return _LockedCp1252(io.BytesIO(), encoding='cp1252', errors='strict')


@pytest.fixture
def cp1252_stdio(monkeypatch):
    monkeypatch.setattr(sys, 'stdout', _cp1252_stream())
    monkeypatch.setattr(sys, 'stderr', _cp1252_stream())


def test_status_print_never_raises_on_cp1252(cp1252_stdio):
    encoding.status_print('⚠️  Risk detected: high')
    encoding.status_print('日本語 “quotes”')


def test_status_print_does_not_parse_markup_from_tool_params(cp1252_stdio):
    # Tool parameters can contain text that looks like Rich markup.
    encoding.status_print("Running tool with parameters: {'content': '[/red] [bold'}")


def test_ensure_utf8_stdio_switches_a_cp1252_stream(monkeypatch):
    stream = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')
    monkeypatch.setattr(sys, 'stdout', stream)
    encoding.ensure_utf8_stdio()
    assert stream.encoding == 'utf-8'
    stream.write('⚠️ ✅')  # would raise UnicodeEncodeError under cp1252


def test_ensure_utf8_stdio_tolerates_missing_streams(monkeypatch):
    # pythonw / windowed PyInstaller builds have no stdout at all.
    monkeypatch.setattr(sys, 'stdout', None)
    monkeypatch.setattr(sys, 'stderr', None)
    encoding.ensure_utf8_stdio()


def test_decode_output_prefers_utf8_then_code_page(monkeypatch):
    assert encoding.decode_output('✅ café'.encode()) == '✅ café'
    assert encoding.decode_output(None) == ''
    monkeypatch.setattr(encoding.locale, 'getpreferredencoding', lambda _=False: 'cp1252')
    assert encoding.decode_output('café'.encode('cp1252')) == 'café'


def test_utf8_child_env_forces_python_children_to_utf8():
    env = encoding.utf8_child_env({'PATH': '/bin'})
    assert env['PYTHONIOENCODING'] == 'utf-8'
    assert env['PATH'] == '/bin'


def test_strip_pyinstaller_env_noop_when_not_frozen(monkeypatch):
    monkeypatch.setattr(sys, 'frozen', False, raising=False)
    sample = {
        'PATH': '/usr/bin',
        'LD_LIBRARY_PATH': '/opt/app/_internal',
        'LD_LIBRARY_PATH_ORIG': '/usr/lib/custom',
        'DYLD_LIBRARY_PATH': '/opt/app/_internal',
        'DYLD_LIBRARY_PATH_ORIG': '/usr/local/lib',
        '_MEIPASS2': '/tmp/_MEI123',
        '_PYI_APPLICATION_HOME_DIR': '/opt/app/_internal',
        '_PYI_ARCHIVE_FILE': '/opt/app/cognitrix-engine',
        '_PYI_PARENT_PROCESS_LEVEL': '1',
        '_PYI_LINUX_PROCESS_NAME': 'cognitrix-engine',
        'TCL_LIBRARY': '/opt/app/_internal/tcl',
        'TK_LIBRARY': '/opt/app/_internal/tk',
        'SSL_CERT_FILE': '/opt/app/_internal/certifi/cacert.pem',
    }
    expected = dict(sample)
    assert encoding.strip_pyinstaller_env(dict(sample)) == expected
    assert encoding.strip_pyinstaller_env(dict(sample), strip_ssl_cert_file=True) == expected


def test_strip_pyinstaller_env_frozen_restores_and_strips(monkeypatch):
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    with_orig = {
        'PATH': '/usr/bin',
        'LD_LIBRARY_PATH': '/opt/app/_internal',
        'LD_LIBRARY_PATH_ORIG': '/usr/lib/custom',
        'DYLD_LIBRARY_PATH': '/opt/app/_internal',
        'DYLD_LIBRARY_PATH_ORIG': '/usr/local/lib',
        '_MEIPASS2': '/tmp/_MEI123',
        '_PYI_APPLICATION_HOME_DIR': '/opt/app/_internal',
        '_PYI_ARCHIVE_FILE': '/opt/app/cognitrix-engine',
        '_PYI_PARENT_PROCESS_LEVEL': '1',
        '_PYI_LINUX_PROCESS_NAME': 'cognitrix-engine',
        '_PYI_EXTRA_MARKER': 'abc',
        'TCL_LIBRARY': '/opt/app/_internal/tcl',
        'TK_LIBRARY': '/opt/app/_internal/tk',
        'SSL_CERT_FILE': '/etc/ssl/certs/ca-certificates.crt',
    }
    cleaned = encoding.strip_pyinstaller_env(dict(with_orig))
    assert cleaned == {
        'PATH': '/usr/bin',
        'LD_LIBRARY_PATH': '/usr/lib/custom',
        'DYLD_LIBRARY_PATH': '/usr/local/lib',
        'SSL_CERT_FILE': '/etc/ssl/certs/ca-certificates.crt',
    }

    cleaned_no_ssl = encoding.strip_pyinstaller_env(dict(with_orig), strip_ssl_cert_file=True)
    assert 'SSL_CERT_FILE' not in cleaned_no_ssl

    without_orig = {
        'PATH': '/usr/bin',
        'LD_LIBRARY_PATH': '/opt/app/_internal',
        'DYLD_LIBRARY_PATH': '/opt/app/_internal',
        '_PYI_LINUX_PROCESS_NAME': 'cognitrix-engine',
    }
    assert encoding.strip_pyinstaller_env(without_orig) == {'PATH': '/usr/bin'}


def test_utf8_child_env_strips_pyinstaller_only_when_inheriting_and_frozen(monkeypatch):
    monkeypatch.delenv('PYTHONUTF8', raising=False)
    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/app/_internal')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/usr/lib/custom')
    monkeypatch.setenv('DYLD_LIBRARY_PATH', '/opt/app/_internal')
    monkeypatch.delenv('DYLD_LIBRARY_PATH_ORIG', raising=False)
    monkeypatch.setenv('_MEIPASS2', '/tmp/_MEI123')
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setenv('_PYI_ARCHIVE_FILE', '/opt/app/cognitrix-engine')
    monkeypatch.setenv('TCL_LIBRARY', '/opt/app/_internal/tcl')
    monkeypatch.setenv('TK_LIBRARY', '/opt/app/_internal/tk')
    monkeypatch.setenv('SSL_CERT_FILE', '/etc/ssl/cert.pem')

    # Not frozen: inherited PyInstaller-looking vars are preserved.
    monkeypatch.setattr(sys, 'frozen', False, raising=False)
    unfrozen = encoding.utf8_child_env()
    assert unfrozen['LD_LIBRARY_PATH'] == '/opt/app/_internal'
    assert unfrozen['_PYI_LINUX_PROCESS_NAME'] == 'cognitrix-engine'
    assert unfrozen['PYTHONIOENCODING'] == 'utf-8'

    # Frozen + env=None: strips bundle vars and restores *_ORIG.
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    frozen = encoding.utf8_child_env()
    assert frozen['LD_LIBRARY_PATH'] == '/usr/lib/custom'
    assert 'LD_LIBRARY_PATH_ORIG' not in frozen
    assert 'DYLD_LIBRARY_PATH' not in frozen
    for key in ('_MEIPASS2', '_PYI_LINUX_PROCESS_NAME', '_PYI_ARCHIVE_FILE', 'TCL_LIBRARY', 'TK_LIBRARY'):
        assert key not in frozen
    assert frozen['SSL_CERT_FILE'] == '/etc/ssl/cert.pem'
    assert frozen['PYTHONIOENCODING'] == 'utf-8'
    assert frozen['PYTHONUTF8'] == '1'

    # Pre-existing PYTHONUTF8 (e.g. PYTHONUTF8=0 in CI) is preserved via setdefault.
    monkeypatch.setenv('PYTHONUTF8', '0')
    assert encoding.utf8_child_env()['PYTHONUTF8'] == '0'

    # Frozen + explicit env dict: caller's dict values are left untouched.
    explicit = encoding.utf8_child_env({
        'PATH': '/bin',
        'LD_LIBRARY_PATH': '/explicit/lib',
        '_PYI_LINUX_PROCESS_NAME': 'explicit',
    })
    assert explicit['LD_LIBRARY_PATH'] == '/explicit/lib'
    assert explicit['_PYI_LINUX_PROCESS_NAME'] == 'explicit'
    assert explicit['PYTHONIOENCODING'] == 'utf-8'


def test_shell_child_env_strips_pyinstaller_when_frozen(monkeypatch):
    from cognitrix.common.shell import child_env

    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/app/_internal')
    monkeypatch.delenv('LD_LIBRARY_PATH_ORIG', raising=False)
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setenv('_PYI_PARENT_PROCESS_LEVEL', '1')

    monkeypatch.setattr(sys, 'frozen', False, raising=False)
    unfrozen = child_env()
    assert unfrozen['LD_LIBRARY_PATH'] == '/opt/app/_internal'
    assert unfrozen['_PYI_LINUX_PROCESS_NAME'] == 'cognitrix-engine'

    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    frozen = child_env()
    assert 'LD_LIBRARY_PATH' not in frozen
    assert '_PYI_LINUX_PROCESS_NAME' not in frozen
    assert '_PYI_PARENT_PROCESS_LEVEL' not in frozen
    assert frozen['GIT_PAGER'] == 'cat'

    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/usr/lib/host')
    assert child_env()['LD_LIBRARY_PATH'] == '/usr/lib/host'

    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '')
    assert 'LD_LIBRARY_PATH' not in child_env()


def test_host_subprocess_helpers_strip_pyinstaller_env_when_frozen(monkeypatch):
    from cognitrix.computer import screen_video
    from cognitrix.devices import git_handoff
    from cognitrix.file_changes import snapshots
    from cognitrix.swarms import worktrees
    from cognitrix.tailscale import cli as ts_cli

    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/cognitrix-engine/_internal')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/usr/lib/host')
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)

    # git_handoff._git_env
    gh_env = git_handoff._git_env()
    assert gh_env.get('LD_LIBRARY_PATH') == '/usr/lib/host'
    assert 'LD_LIBRARY_PATH_ORIG' not in gh_env
    assert '_PYI_LINUX_PROCESS_NAME' not in gh_env

    # screen_video._host_env
    sv_env = screen_video._host_env()
    assert sv_env.get('LD_LIBRARY_PATH') == '/usr/lib/host'
    assert '_PYI_LINUX_PROCESS_NAME' not in sv_env

    # snapshots._run_git
    captured: list[dict[str, str]] = []
    monkeypatch.setattr(snapshots.shutil, 'which', lambda _: '/usr/bin/git')
    monkeypatch.setattr(
        snapshots.subprocess,
        'run',
        lambda argv, **kw: captured.append(kw.get('env') or {})
        or subprocess.CompletedProcess(argv, 0, stdout=b'ok', stderr=b''),
    )
    assert snapshots._run_git(['status'], '.') == b'ok'

    # worktrees._git
    monkeypatch.setattr(
        worktrees.subprocess,
        'run',
        lambda argv, **kw: captured.append(kw.get('env') or {})
        or subprocess.CompletedProcess(argv, 0, stdout='ok', stderr=''),
    )
    assert worktrees._git('.', 'status').stdout == 'ok'

    # tailscale.cli._run
    class _FakeProc:
        returncode = 0

        def communicate(self, *_a, **_kw):
            return b'ok', b''

    monkeypatch.setattr(
        ts_cli.subprocess,
        'Popen',
        lambda argv, **kw: captured.append(kw.get('env') or {}) or _FakeProc(),
    )
    assert ts_cli._run(['tailscale', 'status'], 5).ok

    assert len(captured) == 3
    for env in captured:
        assert env.get('LD_LIBRARY_PATH') == '/usr/lib/host'
        assert 'LD_LIBRARY_PATH_ORIG' not in env
        assert '_PYI_LINUX_PROCESS_NAME' not in env


def test_run_whitelisted_decodes_bytes_output(monkeypatch):
    captured = {}

    def fake_run(argv, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout='✅ café'.encode(), stderr=b'')

    monkeypatch.setattr(safe_exec.subprocess, 'run', fake_run)
    out = safe_exec.run_whitelisted('ls', host_process_mode=HostProcessMode.TRUSTED_LOCAL)
    assert '✅ café' in out
    assert 'text' not in captured  # bytes in, decoded by decode_output
    assert captured['env']['PYTHONIOENCODING'] == 'utf-8'


@pytest.mark.asyncio
async def test_risky_tool_call_succeeds_with_cp1252_stdout(monkeypatch, cp1252_stdio):
    monkeypatch.setenv('COGNITRIX_AUTO_APPROVE', '1')
    llm = LLM(provider='openai', base_url='http://x', api_key='k', model='m')
    agent = Agent(name='A', llm=llm, system_prompt='sys', tools=[
        Tool(name='Create Agent', description='d', parameters={}),
    ])
    monkeypatch.setattr(
        'cognitrix.agents.base.ToolManager.get_by_name',
        staticmethod(lambda name: Tool(name=name, description='d', parameters={})),
    )
    # Same assessment the real detector gives the reported create_agent call.
    monkeypatch.setattr(
        'cognitrix.safety.destructive_ops.DestructiveOpDetector.analyze',
        lambda self, name, args: RiskAssessment(
            risk_level=RiskLevel.HIGH, categories=['file_deletion'],
            details='File or directory deletion', confidence=1.0,
        ),
    )

    async def fake_run_tool(self, tool, params, **kw):
        return ToolResult(success=True, data='Agent "Coder" created successfully')

    monkeypatch.setattr(
        'cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool
    )

    result = await agent.call_tools([{
        'name': 'Create Agent',
        'tool_call_id': 'c1',
        'arguments': {'name': 'Coder', 'description': 'Don’t delete files ✅ [/red]'},
    }])
    entry = result['result'][0]
    assert entry['success'] is True, entry
    assert 'created successfully' in entry['data']
