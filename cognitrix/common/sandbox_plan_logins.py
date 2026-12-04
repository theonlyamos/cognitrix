"""Signing Codex and Gemini CLI in to the person's plan for their sandbox, and
keeping those sign-ins working (see common/sandbox_plans.py for how runs use
them without ever getting the real thing).

* Codex: Codex's own app-server, run in the sandbox as a user of its own
  (``PLANS_DESKTOP``, never an agent), signs in with ChatGPT by device code
  (``account/login/start`` with ``chatgptDeviceCode``); the person opens the
  link and types the code. The server watches the sign-in to its end
  (Settings may be closed meanwhile), keeps the ``auth.json`` it wrote and
  removes it from the sandbox.
* Gemini CLI: the same Google sign-in Gemini CLI does without a browser
  (its OAuth client, read from the person's own sandbox and kept with the
  sign-in; PKCE; Google's code page): the person opens Google's page and
  pastes the code it shows.
* Renewals all happen here, one at a time per person and CLI: before a run
  when one is due, and when a running CLI asks (the key proxy hands its
  request to ``broker_refresh``). A renewal is tied to the sign-in it renews
  (its version), and a sign-in is saved only while the attempt that made it
  is still the current one, so neither can undo a newer sign-in.
* Limits: Codex's with ``account/rateLimits/read`` in the running sandbox
  (never woken for it); Gemini CLI's by the server, from Code Assist.

Nothing secret is ever printed in the sandbox: the sign-in file a Codex
sign-in writes is read back with the files API (the terminal and job logs
only see what isn't).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import shlex
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode

from cognitrix.common import sandbox_plans as sp

logger = logging.getLogger('cognitrix.log')

# The sandbox "agent" sign-ins are made as: a Linux user and home of their
# own, so no agent's folder ever holds a real sign-in.
PLANS_DESKTOP = 'plan-signins'
LOGIN_TTL = 15 * 60  # a device code and Google's code both last about this long
WATCH_EVERY = 3.0
# A ChatGPT sign-in left unused for long stops working; renewing it every few
# days (before a run, or when its limits are read) keeps it alive.
CODEX_RENEW_AFTER = timedelta(days=3)
# Several runs asking to renew at once get the one renewal.
RENEWED_JUST_NOW = timedelta(seconds=60)
GOOGLE_MIN_LEFT = 6 * 60  # Gemini CLI renews when 5 minutes are left
CHECK_TIMEOUT = 90
CODEX_TOKEN = 'https://auth.openai.com/oauth/token'  # noqa: S105 - a URL

_pending: dict[tuple[str, str], dict[str, Any]] = {}
_pending_lock = threading.RLock()
_renew_locks: dict[str, threading.Lock] = {}
_renew_locks_guard = threading.Lock()


class LoginError(sp.PlanSignInError):
    def __init__(self, message: str, *, code: str = '', status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status


class SignedOut(LoginError):
    """The provider no longer accepts the saved sign-in (or it was removed
    or replaced in Cognitrix): only signing in again helps."""


def _owner(user_id: Any) -> str:
    return sp.person_key(user_id)


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_time(value: Any) -> datetime | None:
    from cognitrix.usage.harness_limits import parse_time
    return parse_time(value)


def _renew_lock(name: str) -> threading.Lock:
    with _renew_locks_guard:
        return _renew_locks.setdefault(name, threading.Lock())


def _sandbox_on() -> None:
    """Sign-ins start the person's sandbox: never when the admin turned the
    sandboxed computer off."""
    from cognitrix.computer.sandbox.client import sandbox_mode
    if not sandbox_mode():
        raise LoginError("The agents' sandboxed computer is off on this server.")


def _running_box(user_id: Any) -> Any:
    """The person's sandbox when it is already running (never woken)."""
    try:
        from cognitrix.computer.sandbox.client import get_manager
        return get_manager().existing(user_id)
    except Exception:
        logger.debug("Couldn't look for the person's sandbox", exc_info=True)
        return None


# --- sign-ins under way -----------------------------------------------------------

def _get_pending(user_id: Any, cli: str) -> dict[str, Any] | None:
    with _pending_lock:
        item = _pending.get((_owner(user_id), cli))
        # A Codex sign-in under way is ended by its watcher (_step); the rest here.
        if item and time.time() - item['started'] > LOGIN_TTL + 60 and (item.get('state') != 'waiting'
                                                                         or cli != 'codex'):
            _pending.pop((_owner(user_id), cli), None)
            return None
        return dict(item) if item else None


def _set_pending(user_id: Any, cli: str, item: dict[str, Any] | None) -> None:
    with _pending_lock:
        if item is None:
            _pending.pop((_owner(user_id), cli), None)
        else:
            _pending[(_owner(user_id), cli)] = item


def pending(user_id: Any, cli: str) -> dict[str, Any] | None:
    """A sign-in under way, as Settings shows it (never anything secret)."""
    item = _get_pending(user_id, cli)
    if not item:
        return None
    return {'state': item.get('state') or 'waiting', 'url': item.get('url') or '', 'code': item.get('code') or '',
            'error': item.get('error') or '', 'expires_at': datetime.fromtimestamp(
                item['started'] + LOGIN_TTL, UTC).isoformat()}


def _commit(user_id: Any, cli: str, attempt: str, value: str, *, hint: str = '',
            meta: dict[str, Any] | None = None) -> bool:
    """Save what sign-in ``attempt`` made, only while it is still the current
    attempt (not cancelled, nor followed by another) and the saved sign-in is
    still the one there when it started."""
    with _pending_lock:
        item = _pending.get((_owner(user_id), cli))
        if not item or item.get('attempt') != attempt or item.get('state') != 'waiting':
            return False
        if sp.store(user_id, cli, value, hint=hint, meta=meta, replace=item.get('version') or ''):
            _pending.pop((_owner(user_id), cli), None)
            return True
        _pending[(_owner(user_id), cli)] = {**item, 'state': 'failed', 'job': None,
                                            'error': 'Your sign-in changed while this one was under way. '
                                                     'Start again if you still want this one.'}
        return False


def _fail(user_id: Any, cli: str, attempt: str, error: str) -> None:
    with _pending_lock:
        item = _pending.get((_owner(user_id), cli))
        if item and item.get('attempt') == attempt and item.get('state') == 'waiting':
            _pending[(_owner(user_id), cli)] = {**item, 'state': 'failed', 'error': str(error)[:300], 'job': None}


def forget_person(user_id: Any) -> None:
    for cli in ('codex', 'gemini'):
        try:
            cancel(user_id, cli)
        except Exception:
            logger.debug("Couldn't cancel a plan sign-in", exc_info=True)


def cancel(user_id: Any, cli: str) -> dict[str, Any]:
    with _pending_lock:
        item = _pending.pop((_owner(user_id), cli), None)
    if item and item.get('job'):
        box = _running_box(user_id)  # a stopped computer ended the sign-in already
        if box is not None:
            try:
                ws = _plans_ws(user_id, box=box, quiet=True)
                ws.stop_job(item['job'])
                _remove_dir(ws, item['dir'])
            except Exception:
                logger.debug("Couldn't stop the Codex sign-in in the sandbox", exc_info=True)
    return sp.status(user_id)


# --- the sandbox side ----------------------------------------------------------------

def _plans_ws(user_id: Any, *, box: Any = None, quiet: bool = False):
    from cognitrix.common import sandbox_work as sw
    ws = sw.SandboxWork(user_id, None, box=box, quiet=quiet)
    ws.agent = PLANS_DESKTOP  # never a project's shared desktop, nor an agent's
    return ws


def _logins_dir(ws) -> str:
    return f'{ws.root}/{sp.PLANS_DIR}'


def _remove_dir(ws, folder: str) -> None:
    if f'/{sp.PLANS_DIR}/codex-login-' not in folder:
        return
    try:
        ws.run(f'rm -rf {shlex.quote(folder)}', None, 30, label='Tidy up a plan sign-in')
    except Exception:
        logger.debug("Couldn't tidy a Codex sign-in folder", exc_info=True)


def _read_b64(ws, path: str) -> str | None:
    """A base64 file in the sandbox, decoded ('' when it isn't there)."""
    from cognitrix.common.sandbox_work import SandboxWorkError
    try:
        out = ws.files('read', path=path, numbers=False, limit=200_000)
    except SandboxWorkError as exc:
        if exc.code == 'not_found':
            return ''
        raise
    try:
        return base64.b64decode(''.join(str(out.get('text') or '').split())).decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return None


def _marked(output: str, mark: str) -> dict[str, Any] | None:
    for line in reversed((output or '').splitlines()):
        if line.startswith(mark + ' '):
            try:
                value = json.loads(line[len(mark) + 1:])
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


# Runs in the sandbox with python3 (stdin).
# `python3 - login DIR`: signs in with CODEX_HOME=DIR (nothing touches an
# agent's own ~/.codex) and leaves the sign-in in DIR/auth.b64 for the server.
# `python3 - check`: reads the account and limits with the run's own
# CODEX_HOME (sandbox_plans.files_script: placeholders only).
# It prints only what isn't secret.
CODEX_SCRIPT = r'''
import base64, json, os, queue, subprocess, sys, threading, time
mode = sys.argv[1]
os.umask(0o077)
if mode == 'login':
    home = sys.argv[2]
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, 'config.toml'), 'w') as fh:
        fh.write('cli_auth_credentials_store = "file"\n')
else:
    home = os.environ['CODEX_HOME']
auth = os.path.join(home, 'auth.json')
env = {k: v for k, v in os.environ.items() if k not in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL')}
env['CODEX_HOME'] = home
p = subprocess.Popen(['codex', 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env)
lines = queue.Queue()
threading.Thread(target=lambda: ([lines.put(l) for l in p.stdout], lines.put(None)), daemon=True).start()
seq = [0]
def say(mark, obj):
    print(mark + ' ' + json.dumps(obj), flush=True)
def send(obj):
    p.stdin.write(json.dumps(obj) + '\n')
    p.stdin.flush()
def wait(match, timeout):
    end = time.time() + timeout
    while True:
        try:
            line = lines.get(timeout=max(0.1, end - time.time()))
        except queue.Empty:
            raise RuntimeError('Codex took too long to answer.')
        if line is None:
            raise RuntimeError('Codex stopped before answering.')
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        got = match(msg)
        if got is not None:
            return got
        if time.time() > end:
            raise RuntimeError('Codex took too long to answer.')
def ask(method, params, timeout=60):
    seq[0] += 1
    rid = seq[0]
    send({'id': rid, 'method': method, 'params': params})
    msg = wait(lambda m: m if m.get('id') == rid and ('result' in m or 'error' in m) else None, timeout)
    if 'error' in msg:
        raise RuntimeError(str((msg['error'] or {}).get('message') or msg['error'])[:300])
    return msg.get('result')
def keep():
    # The sign-in for the server: base64 in short lines, readable by the
    # computer's own user (this user's group), never printed.
    if not os.path.exists(auth):
        return False
    with open(auth, 'rb') as fh:
        data = base64.encodebytes(fh.read())
    out = os.path.join(home, 'auth.b64')
    fd = os.open(out + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, 'wb') as fh:
        fh.write(data)
    os.chmod(out + '.tmp', 0o640)
    os.replace(out + '.tmp', out)
    os.chmod(home, 0o750)
    os.chmod(os.path.dirname(home), 0o750)
    return True
def account():
    try:
        got = ask('account/read', {})
    except RuntimeError as exc:
        return {'error': str(exc)}
    acct = (got or {}).get('account') or {}
    return {'type': acct.get('type'), 'email': acct.get('email'), 'planType': acct.get('planType')}
try:
    ask('initialize', {'clientInfo': {'name': 'cognitrix', 'title': 'Cognitrix', 'version': '1'}})
    send({'method': 'initialized', 'params': {}})
    if mode == 'login':
        start = ask('account/login/start', {'type': 'chatgptDeviceCode'})
        say('COGNITRIX_CODE', {'url': start.get('verificationUrl'), 'code': start.get('userCode')})
        login_id = start.get('loginId')
        done = wait(lambda m: m.get('params') or {} if m.get('method') == 'account/login/completed'
                    and (m.get('params') or {}).get('loginId') in (login_id, None) else None, 16 * 60)
        if not done.get('success'):
            say('COGNITRIX_DONE', {'ok': False, 'error': str(done.get('error') or 'The sign-in did not finish.')[:300]})
        else:
            info = account()
            say('COGNITRIX_DONE', {'ok': keep(), 'account': info})
    else:
        info = account()
        limits = None
        try:
            got = ask('account/rateLimits/read', None) or {}
            by_id = got.get('rateLimitsByLimitId') if isinstance(got.get('rateLimitsByLimitId'), dict) else {}
            limits = {'rateLimits': by_id.get('codex') or got.get('rateLimits'),
                      'ordinaryUsageAllowed': got.get('ordinaryUsageAllowed')}
        except RuntimeError as exc:
            info['limits_error'] = str(exc)
        say('COGNITRIX_DONE', {'ok': True, 'account': info, 'limits': limits})
except Exception as exc:
    say('COGNITRIX_DONE', {'ok': False, 'error': str(exc)[:300]})
finally:
    try:
        p.stdin.close()
    except OSError:
        pass
    try:
        p.wait(timeout=5)
    except Exception:
        p.kill()
'''


def _valid_codex(text: str | None) -> dict[str, Any] | None:
    try:
        data = json.loads(text or '')
    except ValueError:
        return None
    tokens = data.get('tokens') if isinstance(data, dict) else None
    if not isinstance(tokens, dict) or not tokens.get('refresh_token') or not tokens.get('access_token'):
        return None
    return data


def _claims(jwt: Any) -> dict[str, Any]:
    try:
        part = str(jwt).split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
    except (IndexError, ValueError, TypeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _codex_meta(data: dict[str, Any], account: dict[str, Any] | None = None) -> dict[str, Any]:
    from cognitrix.usage.harness_limits import codex_plan
    out: dict[str, Any] = {'last_refresh': str(data.get('last_refresh') or '')}
    plan = codex_plan(None, {'account': account}) if account and account.get('planType') else ''
    if plan:
        out['plan'] = plan
    return out


def start_codex(user_id: Any) -> dict[str, Any]:
    """Start a ChatGPT device-code sign-in for Codex in the person's sandbox
    (started if it isn't running: the person asked). Returns the status with
    the link and code to show; the server sees it through to the end."""
    from cognitrix.common.sandbox_work import SandboxWorkError
    _sandbox_on()
    cancel(user_id, 'codex')
    ws = _plans_ws(user_id)
    base = _logins_dir(ws)
    folder = f'{base}/codex-login-{secrets.token_hex(8)}'
    try:
        # Folders of sign-ins that ended while the computer was off go first.
        out = ws.run(f'rm -rf {shlex.quote(base)}/codex-login-*\npython3 - login {shlex.quote(folder)}', None,
                     background=True, stdin=CODEX_SCRIPT, label='Codex sign-in (ChatGPT)')
        job = out['id']
        got = _marked(out.get('output') or '', 'COGNITRIX_CODE') or _marked(out.get('output') or '', 'COGNITRIX_DONE')
        deadline = time.time() + 40
        while got is None and time.time() < deadline:
            read = ws.wait_job(job, 3)
            text = ws.full_output(job)
            got = _marked(text, 'COGNITRIX_CODE') or _marked(text, 'COGNITRIX_DONE')
            if got is None and not read.get('running'):
                got = {'error': (text.strip().splitlines() or ["Codex didn't start in the sandbox."])[-1][:300]}
    except SandboxWorkError as exc:
        raise LoginError(f"Couldn't start the Codex sign-in in your sandbox computer: {exc}") from None
    if not got or not got.get('url') or not got.get('code'):
        _remove_dir(ws, folder)
        why = (got or {}).get('error') or "Codex didn't give a sign-in code in time."
        raise LoginError(f'{why} If ChatGPT says device codes are off, turn on device code sign-in for Codex in '
                         'ChatGPT, Settings, Security, then try again.')
    attempt = secrets.token_hex(8)
    _set_pending(user_id, 'codex', {'state': 'waiting', 'url': got['url'], 'code': got['code'], 'job': job,
                                    'dir': folder, 'started': time.time(), 'attempt': attempt,
                                    'version': sp.version(user_id, 'codex')})
    _watch_in_background(user_id, attempt)
    return sp.status(user_id)


def _watch_in_background(user_id: Any, attempt: str) -> None:
    def watch() -> None:
        while True:
            time.sleep(WATCH_EVERY)
            try:
                if not _step(user_id, attempt):
                    return
            except Exception:
                logger.warning('Watching a Codex sign-in failed', exc_info=True)
                _fail(user_id, 'codex', attempt, 'Cognitrix lost track of this sign-in. Start again.')
                return
    threading.Thread(target=watch, name='codex-plan-sign-in', daemon=True).start()


def _step(user_id: Any, attempt: str) -> bool:
    """Look in on Codex sign-in ``attempt`` once (on the running computer
    only): save it when it finished, say why when it didn't. Returns whether
    it is still under way."""
    from cognitrix.common.sandbox_work import SandboxWorkError
    item = _get_pending(user_id, 'codex')
    if not item or item.get('attempt') != attempt or item.get('state') != 'waiting':
        return False
    box = _running_box(user_id)
    if box is None:
        _fail(user_id, 'codex', attempt, 'Your sandbox computer stopped before the sign-in finished. Start it '
                                         'again from Settings.')
        return False
    ws = _plans_ws(user_id, box=box, quiet=True)
    try:
        read = ws.wait_job(item['job'], 0)
        done = _marked(ws.full_output(item['job']), 'COGNITRIX_DONE')
        if done is None and read.get('running'):
            if time.time() - item['started'] <= LOGIN_TTL + 60:
                return True
            ws.stop_job(item['job'])
            done = {'ok': False, 'error': 'The sign-in code ran out. Start again.'}
        if done is None:
            done = {'ok': False, 'error': 'The sign-in stopped before it finished.'}
        if done.get('ok'):
            data = _valid_codex(_read_b64(ws, f"{item['dir']}/auth.b64"))
            account = done.get('account') if isinstance(done.get('account'), dict) else {}
            if data is None:
                done = {'ok': False, 'error': "Codex signed in but its sign-in file couldn't be read."}
            elif account.get('type') not in (None, 'chatgpt'):
                done = {'ok': False, 'error': 'Codex signed in without ChatGPT, so it has no plan to use.'}
            else:
                _commit(user_id, 'codex', attempt, json.dumps(data), hint=str(account.get('email') or ''),
                        meta=_codex_meta(data, account))
    except SandboxWorkError as exc:
        done = {'ok': False, 'error': f'Your sandbox computer stopped answering ({exc}).'}
    _remove_dir(ws, item['dir'])
    if not done.get('ok'):
        _fail(user_id, 'codex', attempt, str(done.get('error') or 'The sign-in did not finish.'))
    return False


def check_login(user_id: Any, cli: str) -> dict[str, Any]:
    """Look in on a sign-in under way (Settings asks every few seconds). Only
    a computer that's running is asked: a stopped one ended the sign-in."""
    item = _get_pending(user_id, cli)
    if item and cli == 'codex' and item.get('state') == 'waiting':
        _step(user_id, item['attempt'])
    return sp.status(user_id)


def _codex_client_id(data: dict[str, Any], meta: dict[str, Any]) -> str:
    """Codex's OAuth client: the one its own renewals used, else the one the
    sign-in was issued to (its ID token's audience)."""
    if meta.get('client_id'):
        return str(meta['client_id'])
    aud = _claims((data.get('tokens') or {}).get('id_token')).get('aud')
    if isinstance(aud, list):
        aud = next((a for a in aud if isinstance(a, str) and a.startswith('app_')), aud[0] if aud else '')
    return str(aud or '')


def codex_tokens(user_id: Any, version: str, *, client_id: str = '', scope: str = '',
                 force: bool = True) -> dict[str, Any]:
    """Renew the person's Codex sign-in saved as ``version`` (ChatGPT gives a
    new refresh token each time, so only ever here, one at a time) and return
    its tokens. A renewal made in the last minute is shared, not repeated.
    ``force`` False: only when it is due (CODEX_RENEW_AFTER)."""
    with _renew_lock(_owner(user_id) + ':codex'):
        value, saved = sp.read(user_id, 'codex')
        if not value or saved != version:
            raise SignedOut('This Codex sign-in was removed or replaced in Cognitrix.')
        data = _valid_codex(value)
        if data is None:
            raise SignedOut('The saved Codex sign-in is incomplete. Sign in again.')
        last = _parse_time(data.get('last_refresh'))
        fresh = last is not None and _now() - last < (RENEWED_JUST_NOW if force else CODEX_RENEW_AFTER)
        if fresh:
            return data['tokens']
        meta = sp.meta(user_id, 'codex')
        client = client_id or _codex_client_id(data, meta)
        if not client:
            raise LoginError("Couldn't tell which ChatGPT app this Codex sign-in belongs to. Sign in again.")
        try:
            got = _post(CODEX_TOKEN, who='ChatGPT', json_body={
                'client_id': client, 'grant_type': 'refresh_token',
                'refresh_token': data['tokens']['refresh_token'], 'scope': scope or 'openid profile email'})
        except LoginError as exc:
            if exc.status in (400, 401) and _signed_out(f'{exc.code} {exc}'):
                sp.note_problem(user_id, 'codex', 'ChatGPT no longer accepts this Codex sign-in. Sign in again '
                                'in Settings, Models and keys, Coding agent CLIs.', expect=version)
                raise SignedOut(str(exc), code=exc.code, status=exc.status) from None
            raise
        if not got.get('access_token'):
            raise LoginError("ChatGPT didn't renew the Codex sign-in.")
        tokens = dict(data['tokens'])
        for key in ('id_token', 'access_token', 'refresh_token'):
            if got.get(key):
                tokens[key] = got[key]
        data = {**data, 'tokens': tokens, 'last_refresh': _now().strftime('%Y-%m-%dT%H:%M:%S.%fZ')}
        sp.store(user_id, 'codex', json.dumps(data), expect=version,
                 meta={**_codex_meta(data), 'client_id': client})
        return tokens


def _signed_out(message: str) -> bool:
    low = message.lower()
    return any(w in low for w in ('refresh_token', 'refresh token', 'invalid_grant', 'revoked', 'signing in again',
                                  'sign in again', 'log in again', '401 unauthorized'))


def _renew_due(user_id: Any) -> bool:
    last = _parse_time(sp.meta(user_id, 'codex').get('last_refresh'))
    return last is None or _now() - last > CODEX_RENEW_AFTER


def prepare(user_id: Any, cli: str) -> None:
    """Before a CLI runs on the person's plan: renew its sign-in here when
    that's due (Codex every few days; Gemini CLI's access token when it's
    nearly out), so the run rarely has to ask."""
    try:
        value, version = sp.read(user_id, cli)
        if not value:
            return
        if cli == 'codex' and _renew_due(user_id):
            codex_tokens(user_id, version, force=False)
        elif cli == 'gemini':
            google_tokens(user_id, version, min_left=15 * 60)
    except sp.UnreadableSignIn:
        raise
    except LoginError as exc:
        # The run can still renew it itself (through Cognitrix) if it must.
        logger.info("Couldn't renew the %s plan sign-in before a run: %s", cli, exc)


def codex_check(user_id: Any, *, box: Any = None, quiet: bool = False) -> dict[str, Any] | None:
    """Read the Codex account and plan limits with Codex's own app-server in
    the sandbox (on a run's placeholders, like any run), renewing the sign-in
    first when that's due. None when no sign-in is saved."""
    from cognitrix.common.sandbox_work import SandboxWorkError
    value, version = sp.read(user_id, 'codex')  # UnreadableSignIn goes up
    if not value:
        return None
    if _renew_due(user_id):
        codex_tokens(user_id, version, force=False)
    ws = _plans_ws(user_id, box=box, quiet=quiet)
    try:
        out = ws.run('python3 - check', None, CHECK_TIMEOUT, env=sp.env(user_id, 'codex'), stdin=CODEX_SCRIPT,
                     label='Codex plan check')
    except SandboxWorkError as exc:
        raise LoginError(str(exc)) from None
    done = _marked(out.get('output') or '', 'COGNITRIX_DONE')
    if done is None:
        tail = (out.get('output') or '').strip().splitlines()
        raise LoginError((tail[-1][:300] if tail else '') or f"exit code {out.get('exit_code')}")
    account = done.get('account') if isinstance(done.get('account'), dict) else {}
    msg = str(account.get('error') or account.get('limits_error') or '')
    if not account.get('type') and _signed_out(msg):
        sp.note_problem(user_id, 'codex', 'ChatGPT no longer accepts this Codex sign-in. Sign in again in '
                        'Settings, Models and keys, Coding agent CLIs.', expect=version)
    elif account.get('planType'):
        current, saved = sp.read(user_id, 'codex')
        if current and saved == version:
            sp.store(user_id, 'codex', current, expect=version, meta=_codex_meta(json.loads(current), account))
    return {**done, 'version': version}


# --- renewals asked for by running CLIs (the key proxy's broker) -------------------------

def broker_refresh(ref: Any, access_placeholder: str, refresh_placeholder: str, body: bytes,
                   content_type: str) -> tuple[int, dict[str, Any]]:
    """A run's CLI renewing its sign-in with its refresh placeholder: renew the
    saved sign-in here (once, however many runs ask) and answer with the
    run's own placeholders, so the CLI keeps working and the real tokens stay
    in Cognitrix. Returns (HTTP status, JSON body)."""
    cli = ref.cli
    try:
        text = body.decode('utf-8')
        fields = (json.loads(text) if 'json' in (content_type or '').lower()
                  else dict(parse_qsl(text, keep_blank_values=True)))
    except (UnicodeDecodeError, ValueError):
        fields = None
    if not isinstance(fields, dict) or fields.get('grant_type') != 'refresh_token' \
            or fields.get('refresh_token') != refresh_placeholder or not access_placeholder:
        return 400, {'error': 'invalid_request'}
    try:
        if cli == 'codex':
            tokens = codex_tokens(ref.owner, ref.version, client_id=str(fields.get('client_id') or ''),
                                  scope=str(fields.get('scope') or ''))
            return 200, {'id_token': tokens.get('id_token'), 'access_token': access_placeholder,
                         'refresh_token': refresh_placeholder}
        client = (str(fields.get('client_id') or ''), str(fields.get('client_secret') or ''))
        creds = google_tokens(ref.owner, ref.version, client=client if all(client) else None)
        left = int(float(creds.get('expiry_date') or 0) / 1000 - time.time())
        return 200, {'access_token': access_placeholder, 'expires_in': max(60, left),
                     'scope': creds.get('scope') or ' '.join(GOOGLE_SCOPES), 'token_type': 'Bearer'}
    except SignedOut as exc:
        if cli == 'codex':
            return 401, {'error': {'message': str(exc), 'code': 'refresh_token_invalidated'}}
        return 400, {'error': 'invalid_grant', 'error_description': str(exc)}
    except sp.UnreadableSignIn as exc:
        return 400, {'error': 'invalid_grant', 'error_description': str(exc)}
    except LoginError as exc:
        return 502, {'error': 'temporarily_unavailable', 'error_description': str(exc)}


# --- Gemini CLI: Google sign-in --------------------------------------------------------
# Gemini CLI signs in with its own OAuth client: an installed app's client,
# published in its source (packages/core/src/code_assist/oauth2.ts), which
# Google treats as public. Cognitrix reads it from the Gemini CLI in the
# person's own sandbox when they sign in, and keeps it (sealed) with that
# sign-in; a running Gemini CLI's renewal brings its own.
_GOOGLE_CLIENT_COMMAND = (
    'd=$(dirname "$(readlink -f "$(command -v gemini)")") && '
    'grep -rhoE --include="*.js" \'OAUTH_CLIENT_(ID|SECRET) = "[^"]+"\' "$d/.." 2>/dev/null | sort -u | head -4')
GOOGLE_SCOPES = ('https://www.googleapis.com/auth/cloud-platform',
                 'https://www.googleapis.com/auth/userinfo.email',
                 'https://www.googleapis.com/auth/userinfo.profile')
GOOGLE_REDIRECT = 'https://codeassist.google.com/authcode'
GOOGLE_AUTH = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN = 'https://oauth2.googleapis.com/token'  # noqa: S105 - a URL
CODE_ASSIST = 'https://cloudcode-pa.googleapis.com/v1internal'
CODE_ASSIST_META = {'ideType': 'IDE_UNSPECIFIED', 'platform': 'PLATFORM_UNSPECIFIED', 'pluginType': 'GEMINI'}


def _google_client(user_id: Any) -> tuple[str, str]:
    """Gemini CLI's OAuth client (id, secret), read from the Gemini CLI in the
    person's own sandbox (started if need be: the person is signing in)."""
    import re

    from cognitrix.common.sandbox_work import SandboxWorkError
    try:
        out = _plans_ws(user_id).run(_GOOGLE_CLIENT_COMMAND, None, 60, label='Find Gemini CLI sign-in client')
    except SandboxWorkError as exc:
        raise LoginError(f"Couldn't reach your sandbox computer ({exc}).") from None
    found = dict(re.findall(r'OAUTH_CLIENT_(ID|SECRET) = "([^"]+)"', out.get('output') or ''))
    if not found.get('ID') or not found.get('SECRET'):
        raise LoginError("Gemini CLI isn't in your sandbox computer, or its sign-in changed. Update the sandbox "
                         '(Settings, Computer) and try again.')
    return found['ID'], found['SECRET']


def start_gemini(user_id: Any) -> dict[str, Any]:
    _sandbox_on()
    client_id, client_secret = _google_client(user_id)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    state = secrets.token_hex(16)
    url = GOOGLE_AUTH + '?' + urlencode({
        'client_id': client_id, 'redirect_uri': GOOGLE_REDIRECT, 'response_type': 'code',
        'scope': ' '.join(GOOGLE_SCOPES), 'access_type': 'offline', 'prompt': 'consent',
        'code_challenge': challenge, 'code_challenge_method': 'S256', 'state': state})
    _set_pending(user_id, 'gemini', {'state': 'waiting', 'url': url, 'verifier': verifier, 'started': time.time(),
                                     'attempt': secrets.token_hex(8), 'client': (client_id, client_secret),
                                     'version': sp.version(user_id, 'gemini')})
    return sp.status(user_id)


def _post(url: str, *, data: dict[str, Any] | None = None, json_body: Any = None, token: str = '',
          who: str = 'Google') -> dict[str, Any]:
    import httpx
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    try:
        resp = httpx.post(url, data=data, json=json_body, headers=headers, timeout=30)
    except httpx.HTTPError as exc:
        raise LoginError(f"Couldn't reach {who} ({type(exc).__name__}).") from None
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400:
        err = body.get('error') if isinstance(body, dict) else None
        code = (err if isinstance(err, str) else
                str(err.get('code') or err.get('status') or '') if isinstance(err, dict) else '')
        detail = (err.get('message') if isinstance(err, dict) else
                  (body.get('error_description') or err) if isinstance(body, dict) else None) or resp.reason_phrase
        raise LoginError(f'{who} said: {detail}', code=code, status=resp.status_code) from None
    return body if isinstance(body, dict) else {}


def _creds(got: dict[str, Any], old: dict[str, Any] | None = None) -> dict[str, Any]:
    """Google's token answer -> the saved sign-in (oauth_creds.json's fields,
    and the OAuth client it belongs to)."""
    out = dict(old or {})
    for key in ('access_token', 'refresh_token', 'scope', 'token_type', 'id_token'):
        if got.get(key):
            out[key] = got[key]
    try:
        out['expiry_date'] = int((time.time() + float(got.get('expires_in') or 3600)) * 1000)
    except (TypeError, ValueError):
        out['expiry_date'] = int((time.time() + 3600) * 1000)
    return out


def finish_gemini(user_id: Any, code: Any) -> dict[str, Any]:
    item = _get_pending(user_id, 'gemini')
    if not item or not item.get('verifier') or item.get('state') != 'waiting':
        raise LoginError('Start the Google sign-in again: the last one ran out.')
    if time.time() - item['started'] > LOGIN_TTL + 60:
        _set_pending(user_id, 'gemini', None)
        raise LoginError('Start the Google sign-in again: the last one ran out.')
    text = ''.join(str(code or '').split())
    if not text or len(text) > 512:
        raise LoginError("Paste the code Google showed after you signed in.")
    client_id, client_secret = item['client']
    got = _post(GOOGLE_TOKEN, data={'code': text, 'client_id': client_id,
                                    'client_secret': client_secret, 'redirect_uri': GOOGLE_REDIRECT,
                                    'grant_type': 'authorization_code', 'code_verifier': item['verifier']})
    if not got.get('refresh_token') or not got.get('access_token'):
        raise LoginError("Google didn't give a lasting sign-in. Start again and allow every permission asked.")
    creds = {**_creds(got), 'client_id': client_id, 'client_secret': client_secret}
    if not _commit(user_id, 'gemini', item['attempt'], json.dumps(creds),
                   hint=str(_claims(got.get('id_token')).get('email') or '')):
        raise LoginError('This sign-in was cancelled or replaced while Google answered. Start again.')
    return sp.status(user_id)


def google_tokens(user_id: Any, version: str, *, client: tuple[str, str] | None = None,
                  min_left: float = GOOGLE_MIN_LEFT) -> dict[str, Any]:
    """The person's Gemini CLI sign-in saved as ``version``, its access token
    renewed (and kept) when less than ``min_left`` seconds are left. Google's
    refresh token doesn't change. ``client``: the OAuth client a running
    Gemini CLI renewed with, kept when it changed (a newer Gemini CLI)."""
    with _renew_lock(_owner(user_id) + ':gemini'):
        value, saved = sp.read(user_id, 'gemini')
        if not value or saved != version:
            raise SignedOut('This Gemini CLI sign-in was removed or replaced in Cognitrix.')
        creds = json.loads(value)
        changed = False
        if client and (creds.get('client_id'), creds.get('client_secret')) != client:
            creds.update(client_id=client[0], client_secret=client[1])
            changed = True
        if creds.get('access_token') and float(creds.get('expiry_date') or 0) / 1000 > time.time() + min_left:
            if changed:
                sp.store(user_id, 'gemini', json.dumps(creds), expect=version)
            return creds
        if not creds.get('client_id') or not creds.get('client_secret'):
            raise SignedOut('Sign Gemini CLI in again in Settings, Models and keys, Coding agent CLIs.')
        try:
            got = _post(GOOGLE_TOKEN, data={'refresh_token': creds.get('refresh_token'),
                                            'client_id': creds['client_id'], 'client_secret': creds['client_secret'],
                                            'grant_type': 'refresh_token'})
        except LoginError as exc:
            if exc.code == 'invalid_grant' or 'expired or revoked' in str(exc).lower():
                sp.note_problem(user_id, 'gemini', 'Google no longer accepts this Gemini CLI sign-in. Sign in '
                                'again in Settings, Models and keys, Coding agent CLIs.', expect=version)
                raise SignedOut(str(exc), code=exc.code, status=exc.status) from None
            raise
        creds = _creds(got, creds)
        sp.store(user_id, 'gemini', json.dumps(creds), expect=version)
        return creds


def google_access(user_id: Any) -> str:
    """A working access token for the person's Gemini CLI sign-in."""
    value, version = sp.read(user_id, 'gemini')
    if not value:
        raise LoginError('No Gemini CLI sign-in is saved for the sandbox.')
    return str(google_tokens(user_id, version)['access_token'])


def _cloud_project(user_id: Any) -> str:
    """The Google Cloud project the person set for their sandbox (accounts
    that Code Assist serves through a project need it), if any."""
    try:
        from cognitrix.common.sandbox_work import sandbox_env
        saved = sandbox_env(user_id)
    except Exception:
        return ''
    return str(saved.get('GOOGLE_CLOUD_PROJECT') or saved.get('GOOGLE_CLOUD_PROJECT_ID') or '').strip()


def gemini_quota(user_id: Any) -> dict[str, Any]:
    """The person's Gemini CLI plan (tier) and per-model daily quota, as Code
    Assist reports them to Gemini CLI itself."""
    token = google_access(user_id)
    configured = _cloud_project(user_id)
    load: dict[str, Any] = {}
    if configured:
        try:
            load = _post(f'{CODE_ASSIST}:loadCodeAssist', token=token, json_body={
                'cloudaicompanionProject': configured, 'metadata': {**CODE_ASSIST_META, 'duetProject': configured}})
        except LoginError as exc:
            logger.info('Code Assist turned down the configured project, asking without it: %s', exc)
            load = {}
    if not load:
        load = _post(f'{CODE_ASSIST}:loadCodeAssist', json_body={'metadata': CODE_ASSIST_META}, token=token)
    project = load.get('cloudaicompanionProject')
    if isinstance(project, dict):
        project = project.get('id')
    project = project or configured
    tier = (load.get('paidTier') or {}).get('name') or (load.get('currentTier') or {}).get('name') or ''
    if not project:
        return {'plan': tier, 'buckets': [], 'error': 'Gemini CLI has to run once in the sandbox before its '
                'limits can be read.'}
    quota = _post(f'{CODE_ASSIST}:retrieveUserQuota', json_body={'project': project}, token=token)
    buckets = quota.get('buckets') if isinstance(quota.get('buckets'), list) else []
    return {'plan': tier, 'buckets': [b for b in buckets if isinstance(b, dict)]}
