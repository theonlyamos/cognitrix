"""Plan sign-ins for the CLIs in a person's sandbox, and their limits
(common/sandbox_plans.py, usage/harness_limits.py)."""
import json
import os
import subprocess
import sys
import textwrap

import pytest

from cognitrix.common import sandbox_plans as sp
from cognitrix.common import sandbox_work as sw
from cognitrix.providers import harness
from cognitrix.usage import harness_limits as hl

TOKEN = 'sk-ant-oat01-' + 'a' * 60 + 'WXYZ'
USAGE = {'rate_limits_available': True, 'rate_limits': {
    'five_hour': {'utilization': 40, 'resets_at': '2099-12-03T15:40:00Z'},
    'seven_day': {'utilization': 10, 'resets_at': '2099-12-07T09:00:00Z'},
    'model_scoped': [{'display_name': 'Fable', 'utilization': 70, 'resets_at': '2099-12-07T09:00:00Z'}],
}}


@pytest.fixture(autouse=True)
def _workdir(monkeypatch, tmp_path):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(harness, 'installed', lambda: {'codex': '/bin/codex'})
    from cognitrix.providers import saved_keys
    monkeypatch.setattr(saved_keys, 'env_key', lambda provider: '')
    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda provider: '')


def test_a_saved_token_is_sealed_and_never_shown():
    with pytest.raises(sp.PlanSignInError):
        sp.save('u1', 'claude', 'sk-ant-api03-not-a-plan-token')
    with pytest.raises(sp.PlanSignInError):
        sp.save('u1', 'codex', TOKEN)
    got = sp.save('u1', 'claude', TOKEN[:30] + '\n' + TOKEN[30:])  # pasted across two lines
    assert got['clis']['claude'] == {**got['clis']['claude'], 'saved': True, 'hint': 'WXYZ'}
    raw = (sp._file()).read_text()
    assert TOKEN not in raw and 'WXYZ' in raw
    assert sp.token('u1', 'claude') == TOKEN and sp.token('u2', 'claude') == ''
    assert not sp.status('u2')['clis']['claude']['saved']
    sp.remove('u1', 'claude')
    assert sp.token('u1', 'claude') == ''


def test_claude_in_the_sandbox_runs_on_the_plan_and_not_the_key(monkeypatch):
    from cognitrix.common.coding_agents import CodingAgentError
    from cognitrix.common.key_proxy import HiddenValue
    from cognitrix.providers import saved_keys

    with pytest.raises(CodingAgentError, match='plan sign-in'):
        sw.pick_cli('claude', 'u1')
    sp.save('u1', 'claude', TOKEN)
    assert sw.pick_cli('claude', 'u1') == 'claude' and sw.pick_cli('auto', 'u1') == 'claude'
    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda provider: 'sk-ant-api03-key')
    env = sw.cli_env('claude', 'u1')
    assert list(env) == ['CLAUDE_CODE_OAUTH_TOKEN']  # no API key: it would win over the plan
    value = env['CLAUDE_CODE_OAUTH_TOKEN']
    assert isinstance(value, HiddenValue) and str(value) == TOKEN and value.hosts == ('api.anthropic.com',)
    assert sw.plan_in_use('claude', 'u1') and not sw.plan_in_use('claude', 'u2')
    # Someone else (or no one) still gets the API key.
    assert list(sw.cli_env('claude', 'u2')) == ['ANTHROPIC_API_KEY']
    assert list(sw.cli_env('claude')) == ['ANTHROPIC_API_KEY']


def test_sandbox_readings_are_kept_apart_per_person():
    hl.note('claude-code', [hl.window('five_hour', '5-hour session', 90, None, 300)], plan='Max')  # this computer
    sp.save('u1', 'claude', TOKEN)
    owner = hl.sandbox_owner('u1')
    hl.note_sandbox_claude(owner, {'init': {}, 'usage': USAGE, 'events': []})
    assert hl.sandbox_plan_clis('u1') == ('claude-code',) and hl.sandbox_plan_clis('u2') == ()
    shared = hl.snapshot(local=False, owner=owner, sandbox_clis=('claude-code',))
    [row] = shared['clis']
    assert row['where'] == 'sandbox' and {w['id']: w['used'] for w in row['windows']} == {
        'five_hour': 40, 'seven_day': 10, 'seven_day_fable': 70}
    # Someone else's sandbox has nothing of it.
    [other] = hl.snapshot(local=False, owner=hl.sandbox_owner('u2'), sandbox_clis=('claude-code',))['clis']
    assert other['windows'] == [] and other['checked_at'] is None
    both = hl.snapshot(owner=owner, sandbox_clis=('claude-code',))['clis']
    assert [(c['key'], c['where']) for c in both] == [('claude-code', 'computer'), ('codex', 'computer'),
                                                      ('claude-code', 'sandbox')]
    assert not hl.blocking('claude-code', 'sonnet', owner=owner)['blocked']
    # Removing the sign-in drops its readings.
    sp.remove('u1', 'claude')
    assert hl._entries(owner) == {}
    assert hl._load()['claude-code']['windows']['five_hour']['used'] == 90


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'plans.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    yield tmp_path


def _fake_claude(tmp_path, usage, refuse_usage=False):
    """A `claude` that answers the probe's control requests like Claude Code
    (``refuse_usage``: like a `claude setup-token` sign-in without the scope)."""
    script = tmp_path / 'bin' / 'claude'
    script.parent.mkdir()
    script.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, sys
        assert '--model' in sys.argv and 'haiku' in sys.argv
        for line in sys.stdin:
            req = json.loads(line)
            if req['type'] == 'user':
                print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{
                    'rateLimitType': 'seven_day', 'utilization': 0.25, 'status': 'allowed_warning'}}}}), flush=True)
                print(json.dumps({{'type': 'result', 'subtype': 'success'}}), flush=True)
                continue
            rid, sub = req['request_id'], req['request']['subtype']
            if sub == 'get_usage' and {refuse_usage!r}:
                print(json.dumps({{'type': 'control_response', 'response': {{'subtype': 'error', 'request_id': rid,
                    'error': 'OAuth token does not meet scope requirement user:profile'}}}}), flush=True)
                continue
            if sub == 'get_usage':
                assert req['request'].get('skip_behaviors') is True
                print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{
                    'rateLimitType': 'five_hour', 'utilization': 0.4, 'status': 'allowed'}}}}), flush=True)
            # A real initialize answer lists every command and skill: long.
            init = {{'account': {{'subscriptionType': 'max'}}, 'commands': [{{'name': 'x' * 40, 'description': 'y' * 400}}] * 200}}
            body = init if sub == 'initialize' else json.loads({json.dumps(json.dumps(usage))})
            print(json.dumps({{'type': 'control_response', 'response': {{
                'subtype': 'success', 'request_id': rid, 'response': body}}}}), flush=True)
    """))
    script.chmod(0o755)
    return script.parent


def test_the_probe_script_reads_claude_codes_usage(tmp_path):
    bin_dir = _fake_claude(tmp_path, USAGE)
    env = {**os.environ, 'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'}
    out = subprocess.run([sys.executable, '-'], input=hl.SANDBOX_CLAUDE_PROBE, capture_output=True, text=True,
                         env=env, timeout=60)
    reading = hl.parse_sandbox_claude(out.stdout)
    assert reading, out.stderr
    assert reading['usage'] == USAGE and reading['events'][0]['rateLimitType'] == 'five_hour'
    hl.note_sandbox_claude('box', reading)
    entry = hl._entries('box')['claude-code']
    assert entry['plan'] == 'Max' and entry['windows']['seven_day_fable']['used'] == 70


def _probe(tmp_path, *args, **kw):
    bin_dir = _fake_claude(tmp_path, USAGE, **kw)
    env = {**os.environ, 'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'}
    out = subprocess.run([sys.executable, '-', *args], input=hl.SANDBOX_CLAUDE_PROBE, capture_output=True,
                         text=True, env=env, timeout=60)
    return hl.parse_sandbox_claude(out.stdout)


def test_a_token_without_the_usage_scope_reads_limits_from_one_tiny_turn(tmp_path):
    reading = _probe(tmp_path, refuse_usage=True)
    assert 'user:profile' in reading['usage_error'] and reading['events'] == []
    hl.note_sandbox_claude('box', reading)
    assert 'user:profile' in hl._entries('box')['claude-code']['error']
    (tmp_path / 'bin' / 'claude').unlink()
    (tmp_path / 'bin').rmdir()
    reading = _probe(tmp_path, 'ping', refuse_usage=True)
    assert reading['events'][0]['rateLimitType'] == 'seven_day'
    hl.note_sandbox_claude('box', reading)
    entry = hl._entries('box')['claude-code']
    assert entry['windows']['seven_day']['used'] == 25 and 'error' not in entry


async def test_refresh_reads_in_the_running_sandbox_only(monkeypatch):
    from cognitrix.computer.sandbox import client

    sp.save('u1', 'claude', TOKEN)
    calls = []

    class Manager:
        running = False

        def existing(self, user_id):
            return object() if self.running else None

    mgr = Manager()
    monkeypatch.setattr(client, 'get_manager', lambda: mgr)

    def run(self, command, cwd=None, timeout=120, background=False, env=None, stdin=None, label=None):
        calls.append((self.user_id, command, env))
        line = 'COGNITRIX_LIMITS ' + json.dumps({'init': {}, 'usage': USAGE, 'events': []})
        return {'output': 'noise\n' + line + '\n', 'exit_code': 0}

    monkeypatch.setattr(sw.SandboxWork, 'run', run)
    await hl.refresh_sandbox('u1')
    assert calls == []  # not running: a meter never starts the computer
    mgr.running = True
    await hl.refresh_sandbox('u1', force=True)
    [(user, command, env)] = calls
    assert user == 'u1' and command == 'python3 - ping' and list(env) == ['CLAUDE_CODE_OAUTH_TOKEN']
    assert hl._entries(hl.sandbox_owner('u1'))['claude-code']['windows']['five_hour']['used'] == 40
    await hl.refresh_sandbox('u1')  # fresh: not asked again within a minute
    assert len(calls) == 1
    # Nobody without a sign-in gets a probe.
    await hl.refresh_sandbox('u2', force=True)
    assert len(calls) == 1


async def test_a_failed_reading_is_shown_as_an_error(monkeypatch):
    from cognitrix.computer.sandbox import client

    sp.save('u1', 'claude', TOKEN)
    monkeypatch.setattr(client, 'get_manager', lambda: type('M', (), {'existing': lambda self, u: object()})())
    monkeypatch.setattr(sw.SandboxWork, 'run', lambda self, *a, **k: {'output': 'Invalid API key\n', 'exit_code': 1})
    await hl.refresh_sandbox('u1', force=True)
    row = hl.snapshot(local=False, owner=hl.sandbox_owner('u1'), sandbox_clis=('claude-code',))
    assert row['clis'] == [] or row['clis'][0]['error'] == 'Invalid API key'
    assert hl._entries(hl.sandbox_owner('u1'))['claude-code']['error'] == 'Invalid API key'


async def test_a_shared_server_shows_the_persons_sandbox_readings(db, monkeypatch):
    from cognitrix.api.routes import usage as routes
    from cognitrix.common.security import AuthContext
    from cognitrix.models import User
    from cognitrix.tools.utils import invalidate_host_cli_policy_cache

    await User(name='A', email='a@example.com', password='x' * 20).save()
    user = await User.find_one({'email': 'a@example.com'})
    ctx = AuthContext(user=user)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '0')
    invalidate_host_cli_policy_cache()
    hl.note('codex', [hl.window('primary', '5-hour session', 30, None, 300)])  # the server's own: never shown
    assert (await routes.get_harness_limits(False, False, ctx))['clis'] == []
    sp.save(str(user.id), 'claude', TOKEN)
    hl.note_sandbox_claude(hl.sandbox_owner(str(user.id)), {'init': {}, 'usage': USAGE, 'events': []})
    got = await routes.get_harness_limits(False, False, ctx)
    assert [(c['key'], c['where']) for c in got['clis']] == [('claude-code', 'sandbox')]


async def test_the_tool_reads_the_sandbox_on_a_shared_server(monkeypatch):
    from cognitrix.tools.plan_limits import check_plan_limits
    from cognitrix.tools.utils import (
        ToolExecutionContext,
        invalidate_host_cli_policy_cache,
        reset_execution_context,
        set_execution_context,
    )

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '0')
    invalidate_host_cli_policy_cache()
    sp.save('u1', 'claude', TOKEN)
    hl.note_sandbox_claude(hl.sandbox_owner('u1'), {'init': {}, 'usage': USAGE, 'events': []})
    fn = getattr(check_plan_limits, 'run', None) or getattr(check_plan_limits, 'func', None) or check_plan_limits
    token = set_execution_context(ToolExecutionContext(user_id='u1'))
    try:
        out = str(getattr((o := await fn(cli='claude-code', model='claude-fable-5-2')), 'text', None) or o)
    finally:
        reset_execution_context(token)
    assert 'Claude Code in your sandbox computer' in out and '5-hour session: 60% left' in out
    assert 'A turn on claude-fable-5-2 can run now.' in out
    token = set_execution_context(ToolExecutionContext(user_id='u2'))
    try:
        refused = await fn()
    finally:
        reset_execution_context(token)
    assert "don't run on this server" in str(getattr(refused, 'text', None) or refused)


def test_the_probe_prints_only_what_the_reader_needs(tmp_path):
    bin_dir = _fake_claude(tmp_path, USAGE)
    env = {**os.environ, 'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'}
    out = subprocess.run([sys.executable, '-'], input=hl.SANDBOX_CLAUDE_PROBE, capture_output=True, text=True,
                         env=env, timeout=60)
    assert len(out.stdout) < 3000  # the sandbox clips command output at 30,000 characters
    assert hl.parse_sandbox_claude(out.stdout)['init'] == {'account': {'subscriptionType': 'max'}}


def test_no_limits_in_get_usage_pings_and_keeps_the_last_reading(tmp_path):
    no_scope = {'rate_limits_available': False, 'rate_limits': None}
    hl.note_sandbox_claude('box', {'init': {}, 'usage': USAGE, 'events': []})
    bin_dir = _fake_claude(tmp_path, no_scope)
    env = {**os.environ, 'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'}

    def probe(*args):
        out = subprocess.run([sys.executable, '-', *args], input=hl.SANDBOX_CLAUDE_PROBE, capture_output=True,
                             text=True, env=env, timeout=60)
        return hl.parse_sandbox_claude(out.stdout)

    reading = probe()
    assert reading['usage_error'] and not reading.get('pinged')
    hl.note_sandbox_claude('box', reading)
    entry = hl._entries('box')['claude-code']
    # The last good numbers stay; no "no plan" and nothing wiped.
    assert entry['windows']['seven_day']['used'] == 10 and not entry.get('no_plan')
    reading = probe('ping')
    assert reading['pinged'] and reading['events'][-1]['rateLimitType'] == 'seven_day'
    hl.note_sandbox_claude('box', reading)
    entry = hl._entries('box')['claude-code']
    assert entry['windows']['seven_day']['used'] == 25 and entry['pinged_at'] and 'error' not in entry


def test_a_tiny_turn_is_spent_at_most_every_15_minutes():
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    assert hl._ping_due({}, False)
    recent = {'pinged_at': hl.iso(now - timedelta(minutes=5)), 'error_at': hl.iso(now)}
    assert not hl._ping_due(recent, False) and hl._ping_due(recent, True)
    assert not hl._ping_due({'pinged_at': hl.iso(now - timedelta(seconds=20))}, True)
    # Expected scope errors (error_at) never push the next turn back.
    assert hl._ping_due({'pinged_at': hl.iso(now - timedelta(minutes=16)), 'error_at': hl.iso(now)}, False)


def test_a_saved_sandbox_api_key_never_wins_over_the_plan(monkeypatch):
    from cognitrix.common.key_proxy import HiddenValue

    sp.save('u1', 'claude', TOKEN)
    monkeypatch.setattr(sw, 'sandbox_env', lambda user: {'ANTHROPIC_API_KEY': 'saved-api-key',
                                                          'ANTHROPIC_BASE_URL': 'https://elsewhere', 'OTHER': '1'})
    sent = {}
    monkeypatch.setattr(sw.SandboxWork, 'hide_keys', lambda self, env: env)
    monkeypatch.setattr(sw.SandboxWork, '_call', lambda self, m, path, body, **k: sent.update(body) or {'ok': True})
    ws = sw.SandboxWork('u1', None)
    ws.run('claude -p', env=sw.cli_env('claude', 'u1'))
    assert set(sent['env']) == {'CLAUDE_CODE_OAUTH_TOKEN', 'OTHER'}
    assert sent['command'].startswith('unset ') and 'ANTHROPIC_API_KEY' in sent['command'].splitlines()[0]
    assert sent['command'].endswith('claude -p')
    # Without a plan, a saved key goes through as before.
    ws.run('ls', env={'X': HiddenValue('v', ['h'])})
    assert 'ANTHROPIC_API_KEY' in sent['env'] and sent['command'] == 'ls'


def test_the_plan_token_is_proxied_even_with_hiding_off(monkeypatch):
    from cognitrix.common import key_proxy
    from cognitrix.computer.sandbox import client

    sp.save('u1', 'claude', TOKEN)
    monkeypatch.setattr(key_proxy, 'hiding_enabled', lambda: False)

    class Manager:
        def key_proxy_env(self, user_id, box=None):
            return {'HTTPS_PROXY': 'http://proxy'}

    monkeypatch.setattr(client, 'get_manager', lambda: Manager())
    ws = sw.SandboxWork('u1', None)
    out = ws.hide_keys({**sw.cli_env('claude', 'u1'), 'PLAIN': key_proxy.HiddenValue('secret', ['h'])})
    assert TOKEN not in out.values() and 'cgxph' in out['CLAUDE_CODE_OAUTH_TOKEN']
    assert out['PLAIN'] == 'secret' and out['HTTPS_PROXY'] == 'http://proxy'


def test_replacing_or_removing_a_sign_in_stops_the_proxy_filling_it(monkeypatch):
    from cognitrix.common import key_proxy

    proxy = key_proxy.get_proxy()
    person = sp.person_key('u1')
    sp.save('u1', 'claude', TOKEN)
    proxy.placeholder(person, 'CLAUDE_CODE_OAUTH_TOKEN', sp.env('u1', 'claude')['CLAUDE_CODE_OAUTH_TOKEN'])
    assert any(e.value == TOKEN for e in proxy.entries(person).values())
    other = 'sk-ant-oat01-' + 'b' * 60 + 'QRST'
    first = sp.version('u1', 'claude')
    sp.save('u1', 'claude', other)
    assert sp.version('u1', 'claude') != first
    assert not any(e.value == TOKEN for e in proxy.entries(person).values())
    proxy.placeholder(person, 'CLAUDE_CODE_OAUTH_TOKEN', sp.env('u1', 'claude')['CLAUDE_CODE_OAUTH_TOKEN'])
    sp.remove('u1', 'claude')
    assert not any(e.value == other for e in proxy.entries(person).values())


def test_a_probe_of_a_replaced_sign_in_is_dropped():
    sp.save('u1', 'claude', TOKEN)
    owner = hl.sandbox_owner('u1')
    version = sp.version('u1', 'claude')
    sp.save('u1', 'claude', 'sk-ant-oat01-' + 'b' * 60 + 'QRST')
    stored = hl.note_sandbox_claude(owner, {'init': {}, 'usage': USAGE, 'events': []},
                                    still=lambda: sp.version('u1', 'claude') == version)
    assert stored is False and hl._entries(owner) == {}


def test_removing_a_person_purges_their_sign_in():
    from cognitrix.common import key_proxy

    sp.save('u1', 'claude', TOKEN)
    hl.note_sandbox_claude(hl.sandbox_owner('u1'), {'init': {}, 'usage': USAGE, 'events': []})
    key_proxy.get_proxy().placeholder(sp.person_key('u1'), 'X', sp.env('u1', 'claude')['CLAUDE_CODE_OAUTH_TOKEN'])
    sp.purge('u1')
    assert TOKEN[:20] not in sp._file().read_text() and sp._read() == {}
    assert hl._entries(hl.sandbox_owner('u1')) == {}
    assert key_proxy.get_proxy().entries(sp.person_key('u1')) == {}


def test_an_unreadable_sign_in_never_falls_back_to_the_api_key(monkeypatch):
    from cognitrix.common.coding_agents import CodingAgentError
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda provider: 'sk-ant-api03-key')
    sp.save('u1', 'claude', TOKEN)
    data = sp._read()
    data[sp.person_key('u1')]['claude']['v'] = 'enc:v1:not-openable'
    sp._write(data)
    assert sp.status('u1')['clis']['claude'] == {**sp.status('u1')['clis']['claude'], 'saved': True, 'unreadable': True}
    with pytest.raises(CodingAgentError, match="can't be read"):
        sw.pick_cli('claude', 'u1')
    with pytest.raises(CodingAgentError, match="can't be read"):
        sw.pick_cli('auto', 'u1')
    assert sw.plan_in_use('claude', 'u1')
    sp.remove('u1', 'claude')
    assert sw.pick_cli('claude', 'u1') == 'claude'  # removed: the API key again


def test_model_weeks_in_the_sandbox_use_the_sandbox_accounts_model_name():
    owner = hl.sandbox_owner('u1')
    hl.note('claude-code', [], extra={'scoped_name': 'Sonnet'})  # this computer's account
    hl.note('claude-code', [], extra={'scoped_name': 'Fable'}, owner=owner)
    rows, rejected = hl.claude_event({'rateLimitType': 'seven_day_overage_included', 'status': 'rejected'}, owner)
    assert rejected and rows[0]['label'] == 'Weekly · Fable'


async def test_a_reading_never_wakes_the_computer_and_is_quiet(monkeypatch):
    from cognitrix.computer.sandbox import client

    sp.save('u1', 'claude', TOKEN)
    calls = []
    box = object()

    class Manager:
        def existing(self, user_id):
            return box

        def sandbox(self, user_id):  # would wake it
            raise AssertionError('a meter reading must not start or wake the computer')

    monkeypatch.setattr(client, 'get_manager', lambda: Manager())

    def run(self, command, cwd=None, timeout=120, background=False, env=None, stdin=None, label=None):
        calls.append((self._box, self.quiet))
        return {'output': 'COGNITRIX_LIMITS ' + json.dumps({'init': {}, 'usage': USAGE, 'events': []}), 'exit_code': 0}

    monkeypatch.setattr(sw.SandboxWork, 'run', run)
    await hl.refresh_sandbox('u1', force=True)
    assert calls == [(box, True)]


def test_quiet_calls_open_no_terminal(tmp_path, monkeypatch):
    from cognitrix.computer.sandbox import workspace as wsmod

    opened = []
    monkeypatch.setattr(wsmod, 'HOME', str(tmp_path))
    monkeypatch.setattr(wsmod, 'WORK_ROOT', str(tmp_path / 'work'))
    monkeypatch.setattr(wsmod, 'STATE_ROOT', str(tmp_path / '.cognitrix-sandbox'))
    work = wsmod.Workspace(terminal_opener=lambda a, log: opened.append(a))
    assert work.run('main', 'echo hi', show=False)['exit_code'] == 0
    assert opened == []
    work.run('main', 'true')
    import time
    time.sleep(0.2)
    assert opened == ['main']
