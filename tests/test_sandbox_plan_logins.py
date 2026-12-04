"""Codex and Gemini CLI on the person's plan in their sandbox: signing in,
the CLI folder a run gets (placeholders only), the key proxy filling the
sign-in in and answering renewals, and their limits
(common/sandbox_plan_logins.py, common/sandbox_plans.py, common/key_proxy.py)."""
import asyncio
import base64
import json
import os
import shlex
import signal
import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cognitrix.common import key_proxy
from cognitrix.common import sandbox_plan_logins as logins
from cognitrix.common import sandbox_plans as sp
from cognitrix.common import sandbox_work as sw
from cognitrix.providers import harness
from cognitrix.usage import harness_limits as hl

REAL_WATCH = logins._watch_in_background


def _jwt(claims: dict) -> str:
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return f'h.{part}.s'


ID_TOKEN = _jwt({'aud': ['app_test'], 'email': 'me@example.com'})

# A stand-in for `codex app-server`: the requests Cognitrix makes, answered
# the way Codex answers them, writing $CODEX_HOME/auth.json as Codex does.
FAKE_CODEX = textwrap.dedent(r'''
    import json, os, sys, time
    home = os.environ['CODEX_HOME']
    auth = os.path.join(home, 'auth.json')
    assert 'OPENAI_API_KEY' not in os.environ
    def now():
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    def out(obj):
        sys.stdout.write(json.dumps(obj) + '\n')
        sys.stdout.flush()
    for line in sys.stdin:
        msg = json.loads(line)
        m, rid, params = msg.get('method'), msg.get('id'), msg.get('params') or {}
        if m == 'initialize':
            out({'id': rid, 'result': {}})
        elif m == 'account/login/start':
            assert params == {'type': 'chatgptDeviceCode'}
            out({'id': rid, 'result': {'type': 'chatgptDeviceCode', 'loginId': 'L1',
                                       'verificationUrl': 'https://auth.openai.com/codex/device', 'userCode': 'ABCD-1234'}})
            time.sleep(0.3)  # the person types the code
            if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fail')):
                out({'method': 'account/login/completed',
                     'params': {'loginId': 'L1', 'success': False, 'error': 'Device code expired'}})
                continue
            with open(auth, 'w') as fh:
                json.dump({'auth_mode': 'chatgpt', 'last_refresh': now(), 'tokens': {
                    'access_token': 'acc-r1', 'refresh_token': 'r1', 'id_token': os.environ['FAKE_ID_TOKEN'],
                    'account_id': 'acct-1'}}, fh)
            out({'method': 'account/login/completed', 'params': {'loginId': 'L1', 'success': True, 'error': None}})
        elif m == 'account/read':
            out({'id': rid, 'result': {'account': {'type': 'chatgpt', 'email': 'me@example.com', 'planType': 'plus'}}})
        elif m == 'account/rateLimits/read':
            tokens = json.load(open(auth))['tokens']
            # A run's folder: only placeholders, the real tokens stay in Cognitrix.
            assert 'cgxph' in tokens['access_token'] and 'cgxph' in tokens['refresh_token'], tokens
            out({'id': rid, 'result': {'rateLimits': {'planType': 'plus',
                'primary': {'usedPercent': 30, 'windowDurationMins': 300, 'resetsAt': 4102444800},
                'secondary': {'usedPercent': 5, 'windowDurationMins': 10080, 'resetsAt': 4102444800}},
                'ordinaryUsageAllowed': True}})
''')


def _shell(user_id, command: str, env: dict | None) -> tuple[str, dict]:
    """A command and its environment as SandboxWork.run sends them (the
    sign-in's CLI folder set up around it, hidden values as placeholders)."""
    env = dict(env or {})
    before, after = sp.files_script(env)
    drop = sp.competing_for(env)
    if before:
        command = f'{before}trap {shlex.quote(after)} EXIT\ntrap "exit 143" TERM HUP INT\n{command}'
    if drop:
        command = f"unset {' '.join(drop)}\n{command}"
    proxy, person = key_proxy.get_proxy(), sp.person_key(user_id)
    return command, {k: (proxy.placeholder(person, k, v) if isinstance(v, key_proxy.HiddenValue) else str(v))
                     for k, v in env.items()}


class FakeWs:
    """A sandbox agent's shell and files, run on this machine (HOME is the
    agent's folder, as in the sandbox)."""

    def __init__(self, root: Path, bin_dir: Path, user_id='u1', agent='plan-signins'):
        self.root = str(root)
        root.mkdir(parents=True, exist_ok=True)
        self.bin = bin_dir
        self.user_id = user_id
        self.agent = agent
        self.jobs: dict[str, dict] = {}
        self.calls: list[str] = []

    def run(self, command, cwd=None, timeout=120, background=False, env=None, stdin=None, label=None):
        self.calls.append(command)
        command, env = _shell(self.user_id, command, env)
        full = {'HOME': self.root, 'PATH': f'{self.bin}:{os.environ["PATH"]}', 'FAKE_ID_TOKEN': ID_TOKEN, **env}
        proc = subprocess.Popen(['bash', '-c', command], cwd=self.root, env=full, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        job = {'proc': proc, 'out': []}
        jid = f'sbx_{len(self.jobs) + 1}'
        self.jobs[jid] = job

        def pump():
            if stdin is not None:
                proc.stdin.write(stdin)
            proc.stdin.close()
            for line in proc.stdout:
                job['out'].append(line)
        t = threading.Thread(target=pump, daemon=True)
        t.start()
        job['thread'] = t
        if background:
            time.sleep(0.5)
            return {'id': jid, 'running': proc.poll() is None, 'output': ''.join(job['out'])}
        proc.wait(timeout)
        t.join(5)
        return {'id': jid, 'running': False, 'exit_code': proc.returncode, 'output': ''.join(job['out'])}

    def wait_job(self, jid, seconds):
        job = self.jobs[jid]
        try:
            job['proc'].wait(seconds or 0.01)
        except subprocess.TimeoutExpired:
            pass
        if job['proc'].poll() is not None:
            job['thread'].join(5)
        return {'id': jid, 'running': job['proc'].poll() is None}

    def full_output(self, jid):
        return ''.join(self.jobs[jid]['out'])

    def stop_job(self, jid):
        self.jobs[jid]['proc'].kill()
        return {}

    def files(self, op, **body):
        assert op == 'read'
        path = body['path']
        if not os.path.exists(path):
            raise sw.SandboxWorkError('not_found', 'File not found')
        return {'text': open(path).read()}


@pytest.fixture(autouse=True)
def _workdir(monkeypatch, tmp_path):
    from cognitrix.computer.sandbox import client
    from cognitrix.config import settings
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(harness, 'installed', lambda: {})
    monkeypatch.setattr(saved_keys, 'env_key', lambda provider: '')
    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda provider: 'sk-proj-openai-key')
    monkeypatch.setattr(client, 'sandbox_mode', lambda: 'docker')
    monkeypatch.setattr(logins, '_watch_in_background', lambda user_id, attempt: None)
    monkeypatch.setattr(key_proxy, '_proxy', None)
    logins._pending.clear()


@pytest.fixture
def running(monkeypatch):
    state = {'box': object()}
    monkeypatch.setattr(logins, '_running_box', lambda user_id: state['box'])
    return state


@pytest.fixture
def box(tmp_path, monkeypatch, running):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'fake_codex.py').write_text(FAKE_CODEX)
    codex = bin_dir / 'codex'
    codex.write_text(f'#!/bin/sh\n[ "$1" = app-server ] || exit 2\nexec {shlex.quote(sys.executable)} '
                     f'{shlex.quote(str(bin_dir / "fake_codex.py"))}\n')
    codex.chmod(0o755)
    plans = FakeWs(tmp_path / 'work' / 'plan-signins', bin_dir)
    plans.asked = []  # the computers each call was made on (None: may be started)

    def ws(user_id, box=None, quiet=False):
        plans.asked.append(box)
        return plans
    monkeypatch.setattr(logins, '_plans_ws', ws)
    return plans


@pytest.fixture
def upstream(monkeypatch):
    """ChatGPT's and Google's token endpoints and Code Assist, as the server sees them."""
    calls = []
    state = {'project': None}

    def post(url, *, data=None, json_body=None, token='', who='Google'):
        calls.append((url, data, json_body, token))
        if url == logins.CODEX_TOKEN:
            old = json_body['refresh_token']
            assert json_body['client_id'] == 'app_test' and json_body['grant_type'] == 'refresh_token'
            if old == 'dead':
                raise logins.LoginError('ChatGPT said: Your refresh token has expired.', code='refresh_token_expired',
                                        status=401)
            new = old[:-1] + str(int(old[-1]) + 1)  # a new refresh token every time
            return {'access_token': 'acc-' + new, 'refresh_token': new, 'id_token': ID_TOKEN}
        if url == logins.GOOGLE_TOKEN and data['grant_type'] == 'authorization_code':
            if data['code'] != '4/good':
                raise logins.LoginError('Google said: invalid_grant', code='invalid_grant', status=400)
            return {'access_token': 'ya29.one', 'refresh_token': '1//keep', 'expires_in': 3599,
                    'scope': ' '.join(logins.GOOGLE_SCOPES), 'token_type': 'Bearer',
                    'id_token': _jwt({'email': 'me@example.com'})}
        if url == logins.GOOGLE_TOKEN:
            assert data['refresh_token'] == '1//keep'
            if data['client_id'] == 'gone':
                raise logins.LoginError('Google said: Token has been expired or revoked.', code='invalid_grant',
                                        status=400)
            return {'access_token': 'ya29.two', 'expires_in': 3599, 'token_type': 'Bearer'}  # no new refresh token
        if url.endswith(':loadCodeAssist'):
            state['load'] = json_body
            tier = {'currentTier': {'id': 'standard-tier', 'name': 'Gemini Code Assist'}}
            return tier if json_body.get('cloudaicompanionProject') else {**tier, 'cloudaicompanionProject': 'proj-1'}
        if url.endswith(':retrieveUserQuota'):
            state['project'] = json_body['project']
            return {'buckets': [
                {'modelId': 'gemini-3-pro', 'remainingFraction': 0.25, 'resetTime': '2099-01-01T00:00:00Z'},
                {'modelId': 'gemini-3-pro', 'remainingFraction': 0.5, 'resetTime': '2099-01-01T00:00:00Z'},
                {'modelId': 'gemini-3-flash', 'remainingFraction': 0, 'resetTime': '2099-01-01T00:00:00Z'}]}
        raise AssertionError(url)
    monkeypatch.setattr(logins, '_post', post)
    monkeypatch.setattr(logins, '_google_client', lambda user_id: ('cid.apps.googleusercontent.com', 'client-secret'))
    state['calls'] = calls
    return state


def _codex_token_calls(upstream):
    return [c for c in upstream['calls'] if c[0] == logins.CODEX_TOKEN]


def _sign_in_codex(box):
    got = logins.start_codex('u1')
    login = got['clis']['codex']['login']
    assert login['state'] == 'waiting' and login['code'] == 'ABCD-1234'
    assert login['url'] == 'https://auth.openai.com/codex/device'
    for _ in range(50):
        got = logins.check_login('u1', 'codex')
        if got['clis']['codex']['saved']:
            break
        time.sleep(0.1)
    return got


def _age(cli: str, **changes):
    value, version = sp.read('u1', cli)
    data = json.loads(value)
    if cli == 'codex':
        data['last_refresh'] = (datetime.now(UTC) - timedelta(days=4)).strftime('%Y-%m-%dT%H:%M:%SZ')
    data.update(changes)
    assert sp.store('u1', cli, json.dumps(data), expect=version, meta={'last_refresh': data.get('last_refresh', '')})


def _saved(cli: str) -> dict:
    return json.loads(sp.token('u1', cli))


# --- signing in ----------------------------------------------------------------------

def test_codex_signs_in_with_a_device_code_and_nothing_secret_is_printed(box):
    got = _sign_in_codex(box)
    row = got['clis']['codex']
    assert row['saved'] and row['login'] is None
    assert row['hint'] == 'me@example.com' and row['plan'] == 'ChatGPT Plus'
    assert _saved('codex')['tokens']['refresh_token'] == 'r1'
    # The terminal saw only the link and the code; the sign-in's folder is gone.
    printed = ''.join(''.join(j['out']) for j in box.jobs.values())
    assert 'r1"' not in printed and 'acc-' not in printed and 'ABCD-1234' in printed
    assert not list((Path(box.root) / sp.PLANS_DIR).glob('codex-login-*'))
    # Sealed at rest.
    assert 'refresh_token' not in sp._file().read_text()


def test_a_codex_sign_in_finishes_with_settings_closed(box, monkeypatch):
    monkeypatch.setattr(logins, '_watch_in_background', REAL_WATCH)
    monkeypatch.setattr(logins, 'WATCH_EVERY', 0.1)
    logins.start_codex('u1')
    for _ in range(80):  # nobody asks: the server sees it through
        if sp.has('u1', 'codex'):
            break
        time.sleep(0.1)
    assert sp.has('u1', 'codex') and sp.status('u1')['clis']['codex']['login'] is None
    time.sleep(0.3)
    assert not list((Path(box.root) / sp.PLANS_DIR).glob('codex-login-*'))


def test_a_failed_codex_sign_in_says_why_and_can_be_cancelled(box, tmp_path):
    (tmp_path / 'bin' / 'fail').write_text('')
    logins.start_codex('u1')
    for _ in range(50):
        row = logins.check_login('u1', 'codex')['clis']['codex']
        if row['login']['state'] == 'failed':
            break
        time.sleep(0.1)
    assert row['login']['error'] == 'Device code expired' and not row['saved']
    assert logins.cancel('u1', 'codex')['clis']['codex']['login'] is None


def test_a_stopped_computer_ends_the_sign_in_and_is_never_woken_to_check(box, running):
    logins.start_codex('u1')
    running['box'] = None
    asked = len(box.asked)
    row = logins.check_login('u1', 'codex')['clis']['codex']
    assert row['login']['state'] == 'failed' and 'stopped' in row['login']['error']
    logins.cancel('u1', 'codex')
    assert len(box.asked) == asked  # neither the check nor the cancel touched the computer


def test_a_cancelled_or_older_sign_in_never_undoes_a_newer_one(box, upstream):
    # Gemini: two starts, the first one's code arrives late.
    logins.start_gemini('u1')
    first = logins._get_pending('u1', 'gemini')['attempt']
    logins.start_gemini('u1')
    assert not logins._commit('u1', 'gemini', first, '{"refresh_token": "old"}')
    assert not sp.has('u1', 'gemini')
    # Cancelled while Google answered: not saved.
    logins.cancel('u1', 'gemini')
    with pytest.raises(logins.LoginError, match='Start the Google sign-in again'):
        logins.finish_gemini('u1', '4/good')
    # A sign-in saved meanwhile (another tab): this one isn't saved over it.
    logins.start_gemini('u1')
    attempt = logins._get_pending('u1', 'gemini')['attempt']
    sp.store('u1', 'gemini', json.dumps({'refresh_token': 'other-tab'}))
    assert not logins._commit('u1', 'gemini', attempt, '{"refresh_token": "mine"}')
    assert _saved('gemini')['refresh_token'] == 'other-tab'
    assert 'changed' in sp.status('u1')['clis']['gemini']['login']['error']
    # Codex: removing the sign-in ends one under way.
    _sign_in_codex(box)
    logins.start_codex('u1')
    sp.remove('u1', 'codex')
    assert sp.status('u1')['clis']['codex']['login'] is None


def test_sign_ins_respect_the_admins_sandbox_switch(box, monkeypatch, upstream):
    from cognitrix.computer.sandbox import client
    _sign_in_codex(box)
    monkeypatch.setattr(client, 'sandbox_mode', lambda: '')
    asked = len(box.asked)
    with pytest.raises(logins.LoginError, match='off'):
        logins.start_codex('u1')
    with pytest.raises(logins.LoginError, match='off'):
        logins.start_gemini('u1')
    assert len(box.asked) == asked
    assert not sp.remove('u1', 'codex')['clis']['codex']['saved']  # removing still works


# --- runs ----------------------------------------------------------------------------

def _agent_home(tmp_path: Path) -> Path:
    home = tmp_path / 'agent'
    (home / '.codex' / 'sessions').mkdir(parents=True)
    (home / '.codex' / 'auth.json').write_text('{"terminal": "login"}')
    (home / '.codex' / 'config.toml').write_text('cli_auth_credentials_store = "keyring"\nmodel = "gpt-x"\n'
                                                  '[mcp_servers.a]\ncommand = "a"\n')
    (home / '.codex' / 'AGENTS.md').write_text('be nice')
    (home / '.gemini').mkdir()
    (home / '.gemini' / 'oauth_creds.json').write_text('{"terminal": "login"}')
    (home / '.gemini' / 'settings.json').write_text(json.dumps({
        'mcpServers': {'x': {'command': 'x'}}, 'security': {'auth': {'selectedType': 'gemini-api-key'}}}))
    (home / '.gemini' / 'GEMINI.md').write_text('be kind')
    return home


def _run(home: Path, env: dict, body: str, **extra) -> subprocess.Popen:
    command, env = _shell('u1', body, env)
    return subprocess.Popen(['bash', '-c', command], env={**env, 'HOME': str(home), 'PATH': os.environ['PATH'],
                            **extra}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)


def test_a_codex_run_gets_a_folder_of_its_own_with_placeholders_only(box, tmp_path, monkeypatch):
    _sign_in_codex(box)
    env = sw.cli_env('codex', 'u1')
    assert sp.plan_var('codex') in env and 'OPENAI_API_KEY' not in env  # an API key would win over the plan
    # As SandboxWork.run sends it: no saved key either.
    ws = sw.SandboxWork('u1', 'agent-1', box=object())
    sent = {}
    monkeypatch.setattr(ws, '_call', lambda method, path, body=None, **kw: sent.update(body) or {'ok': True})
    monkeypatch.setattr(ws, 'hide_keys', lambda e: _shell('u1', '', e)[1])
    monkeypatch.setattr(sw, 'sandbox_env', lambda user_id: {'OPENAI_API_KEY': 'saved-in-settings', 'X': '1'})
    ws.run('codex exec -', None, 60, env=env)
    assert 'OPENAI_API_KEY' not in sent['env'] and sent['env']['X'] == '1'
    assert sent['command'].startswith('unset ') and 'OPENAI_API_KEY' in sent['command'].splitlines()[0]
    assert 'acc-r1' not in json.dumps(sent) and '"r1"' not in json.dumps(sent)
    # Run it as the sandbox would.
    home = _agent_home(tmp_path)
    show = ('echo "home=$CODEX_HOME"; cat "$CODEX_HOME/auth.json"; echo; cat "$CODEX_HOME/config.toml"; '
            'cat "$CODEX_HOME/AGENTS.md"; echo; echo "[$COGNITRIX_PLAN_CODEX]"; touch "$CODEX_HOME/sessions/s1"')
    out, err = _run(home, sw.cli_env('codex', 'u1'), show).communicate(timeout=20)
    assert err == ''
    run_home = out.split('home=', 1)[1].splitlines()[0]
    auth = json.loads(out.splitlines()[1])
    assert 'cgxph' in auth['tokens']['access_token'] and 'cgxph' in auth['tokens']['refresh_token']
    assert auth['tokens']['id_token'] == ID_TOKEN and auth['tokens']['account_id'] == 'acct-1'
    assert 'acc-r1' not in out and '"r1"' not in out
    assert 'cli_auth_credentials_store = "file"\nmodel = "gpt-x"' in out and 'keyring' not in out
    assert 'be nice' in out and '[]' in out
    # The agent's own login is untouched, its sessions kept, the run's folder gone.
    assert (home / '.codex' / 'auth.json').read_text() == '{"terminal": "login"}'
    assert (home / '.codex' / 'sessions' / 's1').exists()
    assert run_home.startswith(str(home / sp.PLANS_DIR / 'codex-run-')) and not Path(run_home).exists()


def test_a_killed_run_leaves_only_placeholders_which_the_next_run_sweeps(box, tmp_path):
    _sign_in_codex(box)
    home = _agent_home(tmp_path)
    long = _run(home, sw.cli_env('codex', 'u1'), 'sleep 30')
    time.sleep(0.6)
    short = _run(home, sw.cli_env('codex', 'u1'), 'cat "$CODEX_HOME/auth.json"')
    assert 'cgxph' in short.communicate(timeout=20)[0]  # overlapping runs each have their own
    [left] = list((home / sp.PLANS_DIR).glob('codex-run-*'))
    os.killpg(long.pid, signal.SIGKILL)  # no cleanup at all
    long.wait(10)
    text = (left / 'auth.json').read_text()
    assert 'cgxph' in text and 'acc-r1' not in text and '"r1"' not in text
    _run(home, sw.cli_env('codex', 'u1'), 'true').wait(20)
    assert not list((home / sp.PLANS_DIR).glob('codex-run-*'))
    assert (home / '.codex' / 'auth.json').read_text() == '{"terminal": "login"}'


def test_a_gemini_run_keeps_the_agents_settings_and_the_admins(upstream, tmp_path):
    logins.start_gemini('u1')
    logins.finish_gemini('u1', '4/good')
    env = sw.cli_env('gemini', 'u1')
    assert {sp.plan_var('gemini'), 'GOOGLE_GENAI_USE_GCA'} <= set(env)
    assert set(sp.competing_for(env)) >= {'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GEMINI_CLI_HOME'}
    assert sw.pick_cli('gemini', 'u1') == 'gemini'
    home = _agent_home(tmp_path)
    show = ('echo "home=$GEMINI_CLI_HOME"; cat "$GEMINI_CLI_HOME/.gemini/settings.json" | tr -d "\\n"; echo; '
            'cat "$GEMINI_CLI_HOME/.gemini/oauth_creds.json"; echo; cat "$GEMINI_CLI_HOME/.gemini/GEMINI.md"; echo; '
            'echo "system=$GEMINI_CLI_SYSTEM_SETTINGS_PATH"')
    out, err = _run(home, env, show, GEMINI_CLI_SYSTEM_SETTINGS_PATH='/etc/gemini-cli/settings.json').communicate(
        timeout=20)
    assert err == ''
    lines = out.splitlines()
    settings, creds = json.loads(lines[1]), json.loads(lines[2])
    assert settings['mcpServers'] == {'x': {'command': 'x'}}
    assert settings['security']['auth']['selectedType'] == 'oauth-personal'
    assert 'cgxph' in creds['access_token'] and 'cgxph' in creds['refresh_token'] and creds['expiry_date']
    assert 'client_secret' not in out and 'ya29.one' not in out and '1//keep' not in out
    assert 'be kind' in out and 'system=/etc/gemini-cli/settings.json' in out  # the admin's settings still apply
    assert (home / '.gemini' / 'oauth_creds.json').read_text() == '{"terminal": "login"}'
    assert not list((home / sp.PLANS_DIR).glob('gemini-run-*'))


# --- the key proxy ------------------------------------------------------------------------

def _placeholders(cli: str) -> tuple[str, str]:
    env = sp.env('u1', cli)
    proxy, person = key_proxy.get_proxy(), sp.person_key('u1')
    var = sp.plan_var(cli)
    return (proxy.placeholder(person, var + '_ACCESS', env[var + '_ACCESS']),
            proxy.placeholder(person, var + '_REFRESH', env[var + '_REFRESH']))


def _fill(text: str, host: str) -> str:
    return key_proxy.fill(text, key_proxy.get_proxy().entries(sp.person_key('u1')), host, set())


def test_the_proxy_fills_in_the_current_access_token_for_the_providers_hosts_only(box, upstream):
    _sign_in_codex(box)
    access, refresh = _placeholders('codex')
    assert _fill(f'Bearer {access}', 'chatgpt.com') == 'Bearer acc-r1'
    assert _fill(f'Bearer {access}', 'evil.example') == f'Bearer {access}'
    assert _fill(f'x {refresh}', 'auth.openai.com') == f'x {refresh}'  # never filled in
    # Renewed in Cognitrix: a running CLI's same placeholder gets the new token.
    _age('codex')
    logins.prepare('u1', 'codex')
    assert _fill(f'Bearer {access}', 'chatgpt.com') == 'Bearer acc-r2'
    # Signed in again (maybe another account): the old run's placeholders stop working.
    sp.remove('u1', 'codex')
    _sign_in_codex(box)
    assert _fill(f'Bearer {access}', 'chatgpt.com') == f'Bearer {access}'


def _token_request(host: str, path: str, body: bytes, content_type: str) -> bytes:
    return (f'POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Type: {content_type}\r\n'
            f'Content-Length: {len(body)}\r\n\r\n').encode()


def _broker(host: str, path: str, body: bytes, content_type: str) -> tuple[int, dict]:
    entries = key_proxy.get_proxy().entries(sp.person_key('u1'))
    head = _token_request(host, path, body, content_type)
    assert key_proxy._plan_endpoint(head, entries, host)
    raw = asyncio.run(key_proxy.KeyProxy._broker(head, body, entries, host))
    status = int(raw.split(b' ', 2)[1])
    return status, json.loads(raw.split(b'\r\n\r\n', 1)[1])


def test_codex_renewals_from_every_run_become_one_renewal_in_cognitrix(box, upstream):
    _sign_in_codex(box)
    version = sp.version('u1', 'codex')
    access, refresh = _placeholders('codex')
    other_access, other_refresh = _placeholders('codex')  # another run, maybe on another desktop
    _age('codex')
    ask = lambda r: json.dumps({'client_id': 'app_test', 'grant_type': 'refresh_token', 'refresh_token': r,  # noqa: E731
                                'scope': 'openid profile email'}).encode()

    async def both():
        entries = key_proxy.get_proxy().entries(sp.person_key('u1'))
        return await asyncio.gather(*(key_proxy.KeyProxy._broker(
            _token_request('auth.openai.com', '/oauth/token', ask(r), 'application/json'), ask(r), entries,
            'auth.openai.com') for r in (refresh, other_refresh)))
    answers = [json.loads(raw.split(b'\r\n\r\n', 1)[1]) for raw in asyncio.run(both())]
    assert len(_codex_token_calls(upstream)) == 1  # one renewal, shared
    assert {a['access_token'] for a in answers} == {access, other_access}
    assert {a['refresh_token'] for a in answers} == {refresh, other_refresh}
    assert all(a['id_token'] == ID_TOKEN for a in answers)
    assert _saved('codex')['tokens']['refresh_token'] == 'r2' and sp.version('u1', 'codex') == version
    assert _fill(f'Bearer {other_access}', 'chatgpt.com') == 'Bearer acc-r2'
    # Not a refresh placeholder of this person's: not answered here.
    entries = key_proxy.get_proxy().entries(sp.person_key('u1'))
    body = ask('real-looking-token')
    assert asyncio.run(key_proxy.KeyProxy._broker(_token_request('auth.openai.com', '/oauth/token', body,
                                                                 'application/json'), body, entries,
                                                  'auth.openai.com')) is None
    # Replaced meanwhile: the old run is told to sign in again.
    sp.store('u1', 'codex', sp.token('u1', 'codex'), meta={'last_refresh': '2000-01-01T00:00:00Z'})
    status, got = logins.broker_refresh(sp.env('u1', 'codex')[sp.plan_var('codex') + '_REFRESH'].__class__(
        owner='u1', cli='codex', field='refresh', version=version, hosts=()), access, refresh, ask(refresh),
        'application/json')
    assert status == 401 and len(_codex_token_calls(upstream)) == 1
    # Removed: its placeholders aren't the proxy's business any more (they go out as they are).
    sp.remove('u1', 'codex')
    assert not key_proxy.get_proxy().entries(sp.person_key('u1'))


def test_a_dead_codex_sign_in_says_so_in_settings(box, upstream):
    _sign_in_codex(box)
    _age('codex', tokens={**_saved('codex')['tokens'], 'refresh_token': 'dead'})
    _, refresh = _placeholders('codex')
    body = json.dumps({'client_id': 'app_test', 'grant_type': 'refresh_token', 'refresh_token': refresh}).encode()
    status, got = _broker('auth.openai.com', '/oauth/token', body, 'application/json')
    assert status == 401 and got['error']['code'] == 'refresh_token_invalidated'
    assert 'Sign in again' in sp.status('u1')['clis']['codex']['problem']


def test_codex_is_renewed_before_a_run_only_when_due(box, upstream):
    _sign_in_codex(box)
    logins.prepare('u1', 'codex')
    assert not _codex_token_calls(upstream)
    version = sp.version('u1', 'codex')
    _age('codex')
    logins.prepare('u1', 'codex')
    assert len(_codex_token_calls(upstream)) == 1 and sp.version('u1', 'codex') == version
    assert _saved('codex')['tokens']['refresh_token'] == 'r2'
    assert not sp.store('u1', 'codex', '{}', expect='gone')  # a renewal of another sign-in is dropped


def test_gemini_renewals_go_through_cognitrix_with_the_clis_own_client(upstream):
    logins.start_gemini('u1')
    logins.finish_gemini('u1', '4/good')
    access, refresh = _placeholders('gemini')
    assert _fill(f'Bearer {access}', 'cloudcode-pa.googleapis.com') == 'Bearer ya29.one'
    _age('gemini', expiry_date=0)
    body = f'refresh_token={refresh}&client_id=cid2&client_secret=secret2&grant_type=refresh_token'.encode()
    status, got = _broker('oauth2.googleapis.com', '/token', body, 'application/x-www-form-urlencoded')
    assert status == 200 and got['access_token'] == access and got['expires_in'] > 3000
    [call] = [c for c in upstream['calls'] if c[0] == logins.GOOGLE_TOKEN and c[1]['grant_type'] == 'refresh_token']
    assert call[1]['client_id'] == 'cid2'  # a newer Gemini CLI's client, kept with this sign-in
    assert _saved('gemini')['client_id'] == 'cid2' and _saved('gemini')['refresh_token'] == '1//keep'
    assert _fill(f'Bearer {access}', 'cloudcode-pa.googleapis.com') == 'Bearer ya29.two'
    # Google's token check takes the token in the body: filled there too.
    head = _token_request('oauth2.googleapis.com', '/tokeninfo', f'access_token={access}'.encode(),
                          'application/x-www-form-urlencoded')
    entries = key_proxy.get_proxy().entries(sp.person_key('u1'))
    head, filled = key_proxy._fill_body(head, f'access_token={access}'.encode(), entries, 'oauth2.googleapis.com')
    assert filled == b'access_token=ya29.two' and b'Content-Length: 21' in head


# --- limits ------------------------------------------------------------------------------

def test_codex_limits_in_the_sandbox_and_a_dead_sign_in(box, running, upstream, monkeypatch):
    from cognitrix.computer.sandbox import client
    _sign_in_codex(box)
    monkeypatch.setattr(client, 'get_manager', lambda: type('M', (), {'existing': lambda self, u: running['box']})())
    asyncio.run(hl.refresh_sandbox('u1', force=True))
    owner = hl.sandbox_owner('u1')
    [row] = hl.snapshot(local=False, owner=owner, sandbox_clis=hl.sandbox_plan_clis('u1'))['clis']
    assert row['key'] == 'codex' and row['where'] == 'sandbox' and row['reports_limits']
    assert {w['label']: w['used'] for w in row['windows']} == {'5-hour session': 30, 'Weekly': 5}
    assert row['plan'] == 'ChatGPT Plus'
    # The computer is off: no reading, and it isn't started for one.
    running['box'] = None
    before = len(box.calls)
    asyncio.run(hl.refresh_sandbox('u1', force=True))
    assert len(box.calls) == before
    # Due for renewal and ChatGPT turns it down: Settings says so.
    _age('codex', tokens={**_saved('codex')['tokens'], 'refresh_token': 'dead'})
    running['box'] = object()
    asyncio.run(hl.refresh_sandbox('u1', force=True))
    assert 'Sign in again' in sp.status('u1')['clis']['codex']['problem']


def test_gemini_signs_in_with_googles_code_page(upstream):
    with pytest.raises(logins.LoginError, match='Start the Google sign-in again'):
        logins.finish_gemini('u1', '4/good')
    url = logins.start_gemini('u1')['clis']['gemini']['login']['url']
    assert url.startswith(logins.GOOGLE_AUTH) and 'code_challenge_method=S256' in url
    assert 'redirect_uri=https%3A%2F%2Fcodeassist.google.com%2Fauthcode' in url and 'access_type=offline' in url
    with pytest.raises(logins.LoginError):
        logins.finish_gemini('u1', '4/bad')
    got = logins.finish_gemini('u1', ' 4/go od '.replace('go od', 'good'))
    row = got['clis']['gemini']
    assert row['saved'] and row['hint'] == 'me@example.com' and row['login'] is None
    exchange = next(c for c in upstream['calls'] if c[1] and c[1].get('code') == '4/good')
    assert exchange[1]['code_verifier'] and exchange[1]['code_verifier'] not in url  # only its hash went out
    creds = _saved('gemini')
    assert creds['refresh_token'] == '1//keep' and creds['expiry_date'] > time.time() * 1000
    assert (creds['client_id'], creds['client_secret']) == ('cid.apps.googleusercontent.com', 'client-secret')


def test_gemini_limits_are_read_by_the_server_without_the_computer(upstream, monkeypatch):
    from cognitrix.computer.sandbox import client
    logins.start_gemini('u1')
    logins.finish_gemini('u1', '4/good')
    # After a restart nothing is cached: the client kept with the sign-in is used.
    monkeypatch.setattr(logins, '_google_client', lambda user_id: (_ for _ in ()).throw(AssertionError('no')))
    monkeypatch.setattr(client, 'get_manager', lambda: (_ for _ in ()).throw(AssertionError('no computer needed')))
    _age('gemini', expiry_date=0)
    asyncio.run(hl.refresh_sandbox('u1', force=True))
    [row] = hl.snapshot(local=False, owner=hl.sandbox_owner('u1'), sandbox_clis=('gemini-cli',))['clis']
    assert row['plan'] == 'Gemini Code Assist' and row['reports_limits']
    assert {w['label']: w['used'] for w in row['windows']} == {'Daily · gemini-3-pro': 75, 'Daily · gemini-3-flash': 100}
    assert _saved('gemini')['access_token'] == 'ya29.two' and _saved('gemini')['refresh_token'] == '1//keep'
    pro = next(w for w in row['windows'] if 'pro' in w['label'])
    flash = next(w for w in row['windows'] if 'flash' in w['label'])
    assert hl.applies('gemini-cli', pro, 'gemini-3-pro') and not hl.applies('gemini-cli', pro, 'gemini-3-flash')
    # The flash bucket meters every flash model, not the lite ones.
    assert hl.applies('gemini-cli', flash, 'gemini-3.5-flash') and hl.applies('gemini-cli', flash, 'gemini-flash-latest')
    assert not hl.applies('gemini-cli', flash, 'gemini-3-flash-lite') and not hl.applies('gemini-cli', flash, 'gemini-3-pro')
    # A Google account served through a project: the one set for the sandbox.
    monkeypatch.setattr(logins, '_cloud_project', lambda user_id: 'my-proj')
    logins.gemini_quota('u1')
    assert upstream['load']['cloudaicompanionProject'] == 'my-proj' and upstream['project'] == 'my-proj'
    # Google stopped accepting it: Settings says so.
    _age('gemini', expiry_date=0, client_id='gone')
    with pytest.raises(logins.SignedOut):
        logins.google_access('u1')
    assert 'Sign in again' in sp.status('u1')['clis']['gemini']['problem'] or \
        'sign in' in sp.status('u1')['clis']['gemini']['problem'].lower()


def test_removing_a_person_drops_their_codex_and_gemini_sign_ins(upstream, box):
    _sign_in_codex(box)
    logins.start_gemini('u1')
    logins.finish_gemini('u1', '4/good')
    logins.start_gemini('u1')  # one under way, too
    sp.purge('u1')
    status = sp.status('u1')['clis']
    assert not status['codex']['saved'] and not status['gemini']['saved'] and status['gemini']['login'] is None


def test_gemini_clis_sign_in_client_is_read_from_the_persons_sandbox(box, tmp_path):
    pkg = tmp_path / 'npm' / 'gemini-cli' / 'bundle'
    pkg.mkdir(parents=True)
    (pkg / 'gemini.js').write_text('#!/usr/bin/env node\n')
    (pkg / 'chunk-1.js').write_text('var OAUTH_CLIENT_ID = "cid.apps.googleusercontent.com";\n'
                                    'var OAUTH_CLIENT_SECRET = "client-secret";\n')
    (Path(box.bin) / 'gemini').symlink_to(pkg / 'gemini.js')
    assert logins._google_client('u1') == ('cid.apps.googleusercontent.com', 'client-secret')
