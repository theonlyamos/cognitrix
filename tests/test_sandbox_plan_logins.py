"""Codex and Gemini CLI on the person's plan in their sandbox: signing in,
the sign-in file a run gets, keeping Codex's renewals in one place, and their
limits (common/sandbox_plan_logins.py, common/sandbox_plans.py)."""
import base64
import json
import os
import shlex
import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cognitrix.common import sandbox_plan_logins as logins
from cognitrix.common import sandbox_plans as sp
from cognitrix.common import sandbox_work as sw
from cognitrix.providers import harness
from cognitrix.usage import harness_limits as hl

# A stand-in for `codex app-server`: the requests Cognitrix makes, answered
# the way Codex answers them, writing $CODEX_HOME/auth.json as Codex does.
FAKE_CODEX = textwrap.dedent(r'''
    import json, os, sys, time
    home = os.environ['CODEX_HOME']
    auth = os.path.join(home, 'auth.json')
    assert 'OPENAI_API_KEY' not in os.environ
    def now():
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    def write(refresh):
        with open(auth, 'w') as fh:
            json.dump({'auth_mode': 'chatgpt', 'last_refresh': now(),
                       'tokens': {'access_token': 'acc-' + refresh, 'refresh_token': refresh, 'id_token': 'x.y.z'}}, fh)
        os.chmod(auth, 0o600)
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
            write('r1')
            out({'method': 'account/login/completed', 'params': {'loginId': 'L1', 'success': True, 'error': None}})
        elif m == 'account/read':
            if params.get('refreshToken'):
                old = json.load(open(auth))['tokens']['refresh_token']
                if old == 'dead':
                    out({'id': rid, 'result': {'account': None, 'requiresOpenaiAuth': True}})
                    continue
                write(old[:-1] + str(int(old[-1]) + 1))  # rotated
            out({'id': rid, 'result': {'account': {'type': 'chatgpt', 'email': 'me@example.com', 'planType': 'plus'}}})
        elif m == 'account/rateLimits/read':
            if json.load(open(auth))['tokens']['refresh_token'] == 'dead':
                out({'id': rid, 'error': {'message': 'GET usage failed: 401 Unauthorized; Please try signing in again.'}})
                continue
            out({'id': rid, 'result': {'rateLimits': {'planType': 'plus',
                'primary': {'usedPercent': 30, 'windowDurationMins': 300, 'resetsAt': 4102444800},
                'secondary': {'usedPercent': 5, 'windowDurationMins': 10080, 'resetsAt': 4102444800}},
                'ordinaryUsageAllowed': True}})
''')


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

    def _env(self, env):
        base = {'HOME': self.root, 'PATH': f'{self.bin}:{os.environ["PATH"]}'}
        merged = {**base, **{k: str(v) for k, v in (env or {}).items()}}
        if any(isinstance(v, sp.PlanFile) for v in (env or {}).values()):
            raise AssertionError('use real_run for plan files')
        return merged

    def run(self, command, cwd=None, timeout=120, background=False, env=None, stdin=None, label=None):
        self.calls.append(command)
        proc = subprocess.Popen(['bash', '-c', command], cwd=self.root, env=self._env(env), stdin=subprocess.PIPE,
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
    from cognitrix.config import settings
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(harness, 'installed', lambda: {})
    monkeypatch.setattr(saved_keys, 'env_key', lambda provider: '')
    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda provider: 'sk-proj-openai-key')
    logins._pending.clear()


@pytest.fixture
def box(tmp_path, monkeypatch):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'fake_codex.py').write_text(FAKE_CODEX)
    codex = bin_dir / 'codex'
    codex.write_text(f'#!/bin/sh\n[ "$1" = app-server ] || exit 2\nexec {shlex.quote(sys.executable)} '
                     f'{shlex.quote(str(bin_dir / "fake_codex.py"))}\n')
    codex.chmod(0o755)
    plans = FakeWs(tmp_path / 'work' / 'plan-signins', bin_dir)
    monkeypatch.setattr(logins, '_plans_ws', lambda user_id, box=None, quiet=False: plans)
    return plans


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


def test_codex_signs_in_with_a_device_code_and_nothing_secret_is_printed(box):
    got = _sign_in_codex(box)
    row = got['clis']['codex']
    assert row['saved'] and row['login'] is None
    assert row['hint'] == 'me@example.com' and row['plan'] == 'ChatGPT Plus'
    saved = json.loads(sp.token('u1', 'codex'))
    assert saved['tokens']['refresh_token'] == 'r1'
    # The terminal saw only the link and the code; the sign-in's folder is gone.
    printed = ''.join(''.join(j['out']) for j in box.jobs.values())
    assert 'r1' not in printed and 'acc-' not in printed and 'ABCD-1234' in printed
    assert not list((Path(box.root) / sp.HANDBACK_DIR).glob('codex-*'))
    # Sealed at rest.
    assert 'refresh_token' not in sp._file().read_text()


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


def test_a_codex_run_gets_the_sign_in_file_only_while_it_runs(box, monkeypatch):
    _sign_in_codex(box)
    env = sw.cli_env('codex', 'u1')
    assert list(env) == [sp.plan_var('codex')]  # no API key: it would win over the plan
    ws = sw.SandboxWork('u1', 'agent-1', box=object())
    sent = {}
    monkeypatch.setattr(ws, '_call', lambda method, path, body=None, **kw: sent.update(body) or {'ok': True})
    monkeypatch.setattr(sw, 'sandbox_env', lambda user_id: {'OPENAI_API_KEY': 'saved-in-settings', 'X': '1'})
    ws.run('codex exec -', None, 60, env=env)
    assert 'OPENAI_API_KEY' not in sent['env'] and sent['env']['X'] == '1'
    assert sent['command'].startswith('unset ') and 'OPENAI_API_KEY' in sent['command'].splitlines()[0]
    # Run it as the sandbox would: the file is there for the CLI, then gone.
    home = Path(box.root).parent / 'agent-1'
    home.mkdir()
    script = sent['command'].replace('codex exec -', 'cat ~/.codex/auth.json; echo; echo "[$COGNITRIX_PLAN_CODEX]"')
    out = subprocess.run(['bash', '-c', script], env={**{k: str(v) for k, v in sent['env'].items()},
                         'HOME': str(home), 'PATH': os.environ['PATH']}, capture_output=True, text=True)
    assert '"refresh_token": "r1"' in out.stdout and '[]' in out.stdout
    assert not (home / '.codex' / 'auth.json').exists()
    assert not list((home / sp.HANDBACK_DIR).glob('codex-handback-*'))  # unchanged: nothing to hand back


def test_codex_renewals_happen_in_one_place_and_a_runs_renewal_comes_back(box):
    _sign_in_codex(box)
    version = sp.version('u1', 'codex')
    old = (datetime.now(UTC) - timedelta(days=4)).strftime('%Y-%m-%dT%H:%M:%SZ')
    sp.store('u1', 'codex', sp.token('u1', 'codex'), expect=version, meta={'last_refresh': old})
    agent = FakeWs(Path(box.root).parent / 'agent-1', box.bin)
    logins.prepare_codex(agent)
    assert json.loads(sp.token('u1', 'codex'))['tokens']['refresh_token'] == 'r2'  # renewed before the run
    assert sp.version('u1', 'codex') == version  # the same sign-in: readings stay
    logins.prepare_codex(agent)
    assert json.loads(sp.token('u1', 'codex'))['tokens']['refresh_token'] == 'r2'  # not due again
    # A run renewed its copy anyway (a 401): the next run starts from it.
    later = (datetime.now(UTC) + timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%SZ')
    back = Path(agent.root) / sp.handback_path('codex', version)
    back.parent.mkdir(parents=True)
    renewed = {'auth_mode': 'chatgpt', 'last_refresh': later,
               'tokens': {'access_token': 'a3', 'refresh_token': 'r3', 'id_token': 'x'}}
    back.write_text(base64.encodebytes(json.dumps(renewed).encode()).decode())
    logins.prepare_codex(agent)
    assert json.loads(sp.token('u1', 'codex'))['tokens']['refresh_token'] == 'r3' and not back.exists()
    # An older copy never wins over the saved one.
    back.write_text(base64.encodebytes(json.dumps({**renewed, 'last_refresh': old, 'tokens': {
        **renewed['tokens'], 'refresh_token': 'r0'}}).encode()).decode())
    logins.prepare_codex(agent)
    assert json.loads(sp.token('u1', 'codex'))['tokens']['refresh_token'] == 'r3' and not back.exists()


def test_a_renewal_of_a_removed_or_replaced_sign_in_is_dropped(box):
    _sign_in_codex(box)
    version = sp.version('u1', 'codex')
    sp.remove('u1', 'codex')
    assert not sp.store('u1', 'codex', '{}', expect=version)
    assert not sp.has('u1', 'codex')


def test_codex_limits_in_the_sandbox_and_a_dead_sign_in(box, monkeypatch):
    import asyncio

    from cognitrix.computer.sandbox import client
    _sign_in_codex(box)
    running = {'box': object()}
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
    # ChatGPT stopped accepting it: Settings says so.
    version = sp.version('u1', 'codex')
    dead = json.loads(sp.token('u1', 'codex'))
    dead['tokens']['refresh_token'] = 'dead'
    sp.store('u1', 'codex', json.dumps(dead), expect=version, meta={'last_refresh': '2000-01-01T00:00:00Z'})
    running['box'] = object()
    asyncio.run(hl.refresh_sandbox('u1', force=True))
    assert 'Sign in again' in sp.status('u1')['clis']['codex']['problem']


# --- Gemini CLI ----------------------------------------------------------------------

@pytest.fixture
def google(monkeypatch):
    calls = []

    def post(url, *, data=None, json_body=None, token=''):
        calls.append((url, data, json_body, token))
        if url == logins.GOOGLE_TOKEN and data['grant_type'] == 'authorization_code':
            if data['code'] != '4/good':
                raise logins.LoginError('Google said: invalid_grant')
            claims = base64.urlsafe_b64encode(json.dumps({'email': 'me@example.com'}).encode()).decode().rstrip('=')
            return {'access_token': 'ya29.one', 'refresh_token': '1//keep', 'expires_in': 3599,
                    'scope': ' '.join(logins.GOOGLE_SCOPES), 'token_type': 'Bearer', 'id_token': f'h.{claims}.s'}
        if url == logins.GOOGLE_TOKEN:
            assert data['refresh_token'] == '1//keep'
            return {'access_token': 'ya29.two', 'expires_in': 3599, 'token_type': 'Bearer'}  # no new refresh token
        if url.endswith(':loadCodeAssist'):
            return {'cloudaicompanionProject': 'proj-1', 'currentTier': {'id': 'standard-tier', 'name': 'Gemini Code Assist'}}
        if url.endswith(':retrieveUserQuota'):
            assert json_body == {'project': 'proj-1'}
            return {'buckets': [
                {'modelId': 'gemini-3-pro', 'remainingFraction': 0.25, 'resetTime': '2099-01-01T00:00:00Z', 'tokenType': 'REQUESTS'},
                {'modelId': 'gemini-3-pro', 'remainingFraction': 0.5, 'resetTime': '2099-01-01T00:00:00Z', 'tokenType': 'TOKENS'},
                {'modelId': 'gemini-3-flash', 'remainingFraction': 1, 'resetTime': '2099-01-01T00:00:00Z'}]}
        raise AssertionError(url)
    monkeypatch.setattr(logins, '_post', post)
    monkeypatch.setattr(logins, '_google_client', lambda user_id, **kw: ('cid.apps.googleusercontent.com', 'client-secret'))
    return calls


def test_gemini_signs_in_with_googles_code_page(google):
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
    verifier = google[1][1]['code_verifier']
    assert verifier and verifier not in url  # only its hash went to the browser
    creds = json.loads(sp.token('u1', 'gemini'))
    assert creds['refresh_token'] == '1//keep' and creds['expiry_date'] > time.time() * 1000


def test_a_gemini_run_signs_in_with_google_and_not_the_key(google, monkeypatch):
    logins.start_gemini('u1')
    logins.finish_gemini('u1', '4/good')
    env = sw.cli_env('gemini', 'u1')
    assert set(env) == {sp.plan_var('gemini'), 'GOOGLE_GENAI_USE_GCA'}
    assert set(sp.competing_for(env)) >= {'GEMINI_API_KEY', 'GOOGLE_API_KEY'}
    before, after = sp.files_script(env)
    assert 'GEMINI_CLI_SYSTEM_SETTINGS_PATH' in before and '.gemini/oauth_creds.json' in after
    assert sw.pick_cli('gemini', 'u1') == 'gemini'


def test_gemini_limits_are_read_by_the_server_without_the_computer(google, monkeypatch):
    import asyncio

    from cognitrix.computer.sandbox import client
    logins.start_gemini('u1')
    logins.finish_gemini('u1', '4/good')
    monkeypatch.setattr(client, 'get_manager', lambda: (_ for _ in ()).throw(AssertionError('no computer needed')))
    asyncio.run(hl.refresh_sandbox('u1', force=True))
    [row] = hl.snapshot(local=False, owner=hl.sandbox_owner('u1'), sandbox_clis=('gemini-cli',))['clis']
    assert row['plan'] == 'Gemini Code Assist' and row['reports_limits']
    assert {w['label']: w['used'] for w in row['windows']} == {'Daily · gemini-3-pro': 75, 'Daily · gemini-3-flash': 0}
    pro = next(w for w in row['windows'] if 'pro' in w['label'])
    assert hl.applies('gemini-cli', pro, 'gemini-3-pro') and not hl.applies('gemini-cli', pro, 'gemini-3-flash')
    # The access token ran out: renewed, and Google's refresh token kept.
    creds = json.loads(sp.token('u1', 'gemini'))
    creds['expiry_date'] = 0
    sp.store('u1', 'gemini', json.dumps(creds), expect=sp.version('u1', 'gemini'))
    assert logins.google_access('u1') == 'ya29.two'
    assert json.loads(sp.token('u1', 'gemini'))['refresh_token'] == '1//keep'


def test_removing_a_person_drops_their_codex_and_gemini_sign_ins(google, box):
    _sign_in_codex(box)
    logins.start_gemini('u1')
    logins.finish_gemini('u1', '4/good')
    logins.start_gemini('u1')  # one under way, too
    sp.purge('u1')
    status = sp.status('u1')['clis']
    assert not status['codex']['saved'] and not status['gemini']['saved'] and status['gemini']['login'] is None


def test_gemini_clis_sign_in_client_is_read_from_the_sandbox_once(box, tmp_path, monkeypatch):
    pkg = tmp_path / 'npm' / 'gemini-cli' / 'bundle'
    pkg.mkdir(parents=True)
    (pkg / 'gemini.js').write_text('#!/usr/bin/env node\n')
    (pkg / 'chunk-1.js').write_text('var OAUTH_CLIENT_ID = "cid.apps.googleusercontent.com";\n'
                                    'var OAUTH_CLIENT_SECRET = "client-secret";\n')
    (Path(box.bin) / 'gemini').symlink_to(pkg / 'gemini.js')
    monkeypatch.setattr(logins, '_google_client_cache', None)
    assert logins._google_client('u1', start=True) == ('cid.apps.googleusercontent.com', 'client-secret')
    assert 'client-secret' not in logins._client_file().read_text()  # sealed
    monkeypatch.setattr(logins, '_google_client_cache', None)
    runs = len(box.calls)
    assert logins._google_client('u1') == ('cid.apps.googleusercontent.com', 'client-secret')
    assert len(box.calls) == runs  # kept: the computer isn't asked again


def test_a_handback_of_a_removed_sign_in_is_never_taken_up(box):
    _sign_in_codex(box)
    old_version = sp.version('u1', 'codex')
    agent = FakeWs(Path(box.root).parent / 'agent-1', box.bin)
    stale = Path(agent.root) / sp.handback_path('codex', old_version)
    stale.parent.mkdir(parents=True)
    later = (datetime.now(UTC) + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    stale.write_text(base64.encodebytes(json.dumps({'auth_mode': 'chatgpt', 'last_refresh': later, 'tokens': {
        'access_token': 'a', 'refresh_token': 'old-account', 'id_token': 'x'}}).encode()).decode())
    # Removed, and signed in again (maybe another account): the old run's renewal is ignored.
    sp.remove('u1', 'codex')
    _sign_in_codex(box)
    logins.prepare_codex(agent)
    assert json.loads(sp.token('u1', 'codex'))['tokens']['refresh_token'] != 'old-account'


def _run_with_plan(home: Path, env: dict, body: str) -> subprocess.Popen:
    before, after = sp.files_script(env)
    script = f'{before}trap {shlex.quote(after)} EXIT\ntrap "exit 143" TERM HUP INT\n{body}'
    return subprocess.Popen(['bash', '-c', script], env={**{k: str(v) for k, v in env.items()}, 'HOME': str(home),
                            'PATH': os.environ['PATH']}, stdout=subprocess.PIPE, text=True)


def test_overlapping_runs_keep_the_sign_in_file_until_the_last_one_ends(tmp_path):
    home = tmp_path / 'agent'
    home.mkdir()
    for cli in ('gemini', 'codex'):
        value = base64.b64encode(b'{"refresh_token": "r"}').decode()
        env = {sp.plan_var(cli): sp.PlanFile(value, cli=cli, path=sp.PLAN_SIGNINS[cli].file, version='v1')}
        target = home / sp.PLAN_SIGNINS[cli].file
        long = _run_with_plan(home, env, 'sleep 1.5; cat ' + shlex.quote(str(target)))
        time.sleep(0.4)
        short = _run_with_plan(home, env, 'true')
        short.wait(10)
        assert target.exists()  # the longer run still needs it
        assert 'refresh_token' in long.communicate(timeout=10)[0]
        assert not target.exists()  # the last one out removes it
        # A run killed without cleaning up doesn't keep it there for good.
        (home / sp.HANDBACK_DIR / f'{cli}-runs' / '999999').write_text('')
        _run_with_plan(home, env, 'true').wait(10)
        assert not target.exists()
