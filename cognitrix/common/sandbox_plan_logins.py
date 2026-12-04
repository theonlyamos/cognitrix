"""Signing Codex and Gemini CLI in to the person's plan for their sandbox, and
keeping those sign-ins working (see common/sandbox_plans.py for why each
works the way it does).

* Codex: Codex's own app-server, run in the sandbox, signs in with ChatGPT by
  device code (``account/login/start`` with ``chatgptDeviceCode``); the person
  opens the link and types the code. Cognitrix keeps the ``auth.json`` it
  wrote, renews it with ``account/read`` ``refreshToken`` (one renewal per
  person at a time) when it's a few days old, and reads the plan's limits
  with ``account/rateLimits/read`` in the same call.
* Gemini CLI: the same Google sign-in Gemini CLI does without a browser
  (its OAuth client, PKCE, Google's code page): the person opens Google's
  page and pastes the code it shows. The server exchanges it, renews the
  access token when it runs out, and reads the limits from Code Assist.

Nothing secret is ever printed in the sandbox: the sign-in file is read
back with the files API (the terminal and job logs only see what isn't).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import shlex
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from cognitrix.common import sandbox_plans as sp

logger = logging.getLogger('cognitrix.log')

# The sandbox "agent" these run as: a Linux user and home of their own, so no
# agent's folder ever holds a sign-in that's being made or renewed.
PLANS_DESKTOP = 'plan-signins'
LOGIN_TTL = 15 * 60  # a device code and Google's code both last about this long
# Codex renews a ChatGPT sign-in about 8 days after the last renewal; renewing
# it here after 3 means a run (at most a few hours) never has to.
CODEX_RENEW_AFTER = timedelta(days=3)
CHECK_TIMEOUT = 90

_pending: dict[tuple[str, str], dict[str, Any]] = {}
_pending_lock = threading.Lock()
_renew_locks: dict[str, threading.Lock] = {}
_renew_locks_guard = threading.Lock()


class LoginError(sp.PlanSignInError):
    pass


def _owner(user_id: Any) -> str:
    return sp.person_key(user_id)


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_time(value: Any) -> datetime | None:
    from cognitrix.usage.harness_limits import parse_time
    return parse_time(value)


# --- sign-ins under way -----------------------------------------------------------

def _get_pending(user_id: Any, cli: str) -> dict[str, Any] | None:
    with _pending_lock:
        item = _pending.get((_owner(user_id), cli))
        if item and time.time() - item['started'] > LOGIN_TTL + 60:
            _pending.pop((_owner(user_id), cli), None)
            return None
        return item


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


def forget_person(user_id: Any) -> None:
    for cli in ('codex', 'gemini'):
        try:
            cancel(user_id, cli)
        except Exception:
            logger.debug("Couldn't cancel a plan sign-in", exc_info=True)


def cancel(user_id: Any, cli: str) -> dict[str, Any]:
    item = _get_pending(user_id, cli)
    _set_pending(user_id, cli, None)
    if item and item.get('job'):
        try:
            ws = _plans_ws(user_id, box=item.get('box'))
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


def _new_dir(ws) -> str:
    return f'{ws.root}/{sp.HANDBACK_DIR}/codex-{secrets.token_hex(8)}'


def _remove_dir(ws, folder: str) -> None:
    if f'/{sp.HANDBACK_DIR}/codex-' not in folder:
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


# Runs in the sandbox with python3 (stdin): `python3 - login|check DIR [refresh]`.
# CODEX_HOME is DIR, so nothing touches an agent's own ~/.codex. It prints
# only what isn't secret; the sign-in is left in DIR/auth.b64 for the server.
CODEX_SCRIPT = r'''
import base64, json, os, queue, subprocess, sys, threading, time
mode, home = sys.argv[1], sys.argv[2]
refresh = 'refresh' in sys.argv[3:]
os.umask(0o077)
os.makedirs(home, exist_ok=True)
with open(os.path.join(home, 'config.toml'), 'w') as fh:
    fh.write('cli_auth_credentials_store = "file"\n')
auth = os.path.join(home, 'auth.json')
seed = os.environ.pop('COGNITRIX_CODEX_AUTH', '')
if seed:
    with open(auth, 'wb') as fh:
        fh.write(base64.b64decode(seed))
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
        got = ask('account/read', {'refreshToken': refresh} if mode == 'check' else {})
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
        say('COGNITRIX_DONE', {'ok': keep(), 'account': info, 'limits': limits})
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
    the link and code to show."""
    from cognitrix.common.sandbox_work import SandboxWorkError
    cancel(user_id, 'codex')
    ws = _plans_ws(user_id)
    try:
        folder = _new_dir(ws)
        out = ws.run(f'python3 - login {shlex.quote(folder)}', None, background=True, stdin=CODEX_SCRIPT,
                     label='Codex sign-in (ChatGPT)')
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
    _set_pending(user_id, 'codex', {'state': 'waiting', 'url': got['url'], 'code': got['code'], 'job': job,
                                    'dir': folder, 'started': time.time(), 'version': sp.version(user_id, 'codex')})
    return sp.status(user_id)


def check_login(user_id: Any, cli: str) -> dict[str, Any]:
    """Look in on a sign-in under way (Settings asks every few seconds)."""
    item = _get_pending(user_id, cli)
    if not item or cli != 'codex' or item.get('state') != 'waiting':
        return sp.status(user_id)
    from cognitrix.common.sandbox_work import SandboxWorkError
    ws = _plans_ws(user_id)
    try:
        read = ws.wait_job(item['job'], 0)
        done = _marked(ws.full_output(item['job']), 'COGNITRIX_DONE')
        if done is None and read.get('running'):
            return sp.status(user_id)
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
                sp.store(user_id, 'codex', json.dumps(data), hint=str(account.get('email') or ''),
                         meta=_codex_meta(data, account))
                _set_pending(user_id, cli, None)
    except SandboxWorkError as exc:
        done = {'ok': False, 'error': f'Your sandbox computer stopped answering ({exc}).'}
    _remove_dir(ws, item['dir'])
    if not done.get('ok'):
        _set_pending(user_id, cli, {**item, 'state': 'failed', 'error': str(done.get('error') or '')[:300],
                                    'job': None})
    return sp.status(user_id)


def _renew_lock(owner: str) -> threading.Lock:
    with _renew_locks_guard:
        return _renew_locks.setdefault(owner, threading.Lock())


def codex_check(user_id: Any, *, renew: bool, box: Any = None, quiet: bool = False) -> dict[str, Any] | None:
    """Run Codex's app-server in the sandbox on the saved sign-in: renew it
    when ``renew`` (keeping the renewed copy), and read the plan's limits.
    One at a time per person. None when no sign-in is saved."""
    from cognitrix.common.sandbox_work import SandboxWorkError
    owner = _owner(user_id)
    with _renew_lock(owner):
        value = sp.token(user_id, 'codex')  # UnreadableSignIn goes up
        if not value:
            return None
        version = sp.version(user_id, 'codex')
        if renew and not _renew_due(user_id):
            renew = False  # renewed by another run while this one waited
        ws = _plans_ws(user_id, box=box, quiet=quiet)
        folder = _new_dir(ws)
        try:
            out = ws.run(f"python3 - check {shlex.quote(folder)}{' refresh' if renew else ''}", None, CHECK_TIMEOUT,
                         env={'COGNITRIX_CODEX_AUTH': base64.b64encode(value.encode()).decode()},
                         stdin=CODEX_SCRIPT, label='Codex plan check')
            done = _marked(out.get('output') or '', 'COGNITRIX_DONE')
            if done is None:
                tail = (out.get('output') or '').strip().splitlines()
                raise LoginError((tail[-1][:300] if tail else '') or f"exit code {out.get('exit_code')}")
            data = _valid_codex(_read_b64(ws, f'{folder}/auth.b64')) if done.get('ok') else None
        except SandboxWorkError as exc:
            raise LoginError(str(exc)) from None
        finally:
            _remove_dir(ws, folder)
        account = done.get('account') if isinstance(done.get('account'), dict) else {}
        if data is not None and json.dumps(data) != value:
            sp.store(user_id, 'codex', json.dumps(data), expect=version, meta=_codex_meta(data, account))
        elif data is not None and json.dumps(data) == value:
            msg = str(account.get('error') or account.get('limits_error') or '')
            if not account.get('type') and _signed_out(msg):
                sp.note_problem(user_id, 'codex', 'ChatGPT no longer accepts this Codex sign-in. Sign in again in '
                                'Settings, Models and keys, Coding agent CLIs.', expect=version)
        return {**done, 'version': version}


def _signed_out(message: str) -> bool:
    low = message.lower()
    return any(w in low for w in ('refresh_token', 'refresh token', 'invalid_grant', 'revoked', 'signing in again',
                                  'sign in again', 'log in again', '401 unauthorized'))


def _renew_due(user_id: Any) -> bool:
    last = _parse_time(sp.meta(user_id, 'codex').get('last_refresh'))
    return last is None or _now() - last > CODEX_RENEW_AFTER


def prepare_codex(ws) -> None:
    """Before Codex runs in an agent's folder on the person's plan: take up a
    sign-in an earlier run renewed, and renew the saved one if it's due, so
    this run gets a copy Codex won't renew again."""
    user_id = ws.user_id
    if not sp.has(user_id, 'codex'):
        return
    _adopt_handback(ws)
    if _renew_due(user_id):
        try:
            codex_check(user_id, renew=True)
        except LoginError as exc:
            # The saved copy may still work for this run; say why it wasn't renewed.
            logger.info("Couldn't renew the Codex plan sign-in before a run: %s", exc)


def _adopt_handback(ws) -> None:
    from cognitrix.common.sandbox_work import SandboxWorkError
    user_id = ws.user_id
    version = sp.version(user_id, 'codex')
    # Only a renewal of the sign-in saved now: one of a removed or replaced
    # sign-in (another account, maybe) is never taken up.
    path = f'{ws.root}/{sp.handback_path("codex", version)}'
    with _renew_lock(_owner(user_id)):
        try:
            text = _read_b64(ws, path)
        except SandboxWorkError:
            return
        if text == '':
            return
        data = _valid_codex(text)
        saved = _parse_time(sp.meta(user_id, 'codex').get('last_refresh'))
        theirs = _parse_time((data or {}).get('last_refresh'))
        if data is not None and theirs and (saved is None or theirs > saved):
            sp.store(user_id, 'codex', json.dumps(data), expect=version, meta=_codex_meta(data))
        try:
            # This one, and any left from sign-ins that are gone.
            ws.run(f'rm -f {shlex.quote(path)} {shlex.quote(ws.root)}/{sp.HANDBACK_DIR}/codex-handback-*.b64', None, 30,
                   label='Tidy up a plan sign-in')
        except SandboxWorkError:
            pass


# --- Gemini CLI: Google sign-in --------------------------------------------------------
# Gemini CLI signs in with its own OAuth client: an installed app's client,
# published in its source (packages/core/src/code_assist/oauth2.ts), which
# Google treats as public. Cognitrix reads it from the Gemini CLI in the
# sandbox image (so it follows Gemini CLI if that ever changes) and keeps it.
_GOOGLE_CLIENT_COMMAND = (
    'd=$(dirname "$(readlink -f "$(command -v gemini)")") && '
    'grep -rhoE --include="*.js" \'OAUTH_CLIENT_(ID|SECRET) = "[^"]+"\' "$d/.." 2>/dev/null | sort -u | head -4')
_google_client_cache: tuple[str, str] | None = None
GOOGLE_SCOPES = ('https://www.googleapis.com/auth/cloud-platform',
                 'https://www.googleapis.com/auth/userinfo.email',
                 'https://www.googleapis.com/auth/userinfo.profile')
GOOGLE_REDIRECT = 'https://codeassist.google.com/authcode'
GOOGLE_AUTH = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN = 'https://oauth2.googleapis.com/token'  # noqa: S105 - a URL
CODE_ASSIST = 'https://cloudcode-pa.googleapis.com/v1internal'
CODE_ASSIST_META = {'ideType': 'IDE_UNSPECIFIED', 'platform': 'PLATFORM_UNSPECIFIED', 'pluginType': 'GEMINI'}


def _client_file():
    from pathlib import Path

    from cognitrix.config import settings
    return Path(settings.workdir) / 'gemini-cli-client.json'


def _google_client(user_id: Any, *, box: Any = None, quiet: bool = False, start: bool = False) -> tuple[str, str]:
    """Gemini CLI's OAuth client (id, secret): kept here once read from the
    sandbox. ``start``: the sandbox may be started to read it (a sign-in the
    person asked for); otherwise only a computer that's already running."""
    global _google_client_cache
    if _google_client_cache:
        return _google_client_cache
    from cognitrix.common.secret_box import SecretBoxError, seal, unseal
    try:
        kept = json.loads(unseal(json.loads(_client_file().read_text(encoding='utf-8'))['v']))
        if kept.get('id') and kept.get('secret'):
            _google_client_cache = (kept['id'], kept['secret'])
            return _google_client_cache
    except (OSError, ValueError, KeyError, TypeError, SecretBoxError):
        pass
    if box is None and not start:
        from cognitrix.computer.sandbox.client import get_manager
        box = get_manager().existing(user_id)
        quiet = True
        if box is None:
            raise LoginError('Gemini CLI limits are read once your sandbox computer has run Gemini CLI.')
    from cognitrix.common.sandbox_work import SandboxWorkError
    try:
        out = _plans_ws(user_id, box=box, quiet=quiet).run(_GOOGLE_CLIENT_COMMAND, None, 60,
                                                          label='Find Gemini CLI sign-in client')
    except SandboxWorkError as exc:
        raise LoginError(f"Couldn't reach your sandbox computer ({exc}).") from None
    found = dict(re.findall(r'OAUTH_CLIENT_(ID|SECRET) = "([^"]+)"', out.get('output') or ''))
    if not found.get('ID') or not found.get('SECRET'):
        raise LoginError("Gemini CLI isn't in your sandbox computer, or its sign-in changed. Update the sandbox "
                         '(Settings, Computer) and try again.')
    _google_client_cache = (found['ID'], found['SECRET'])
    path = _client_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'v': seal(json.dumps({'id': found['ID'], 'secret': found['SECRET']}))}),
                    encoding='utf-8')
    return _google_client_cache


def start_gemini(user_id: Any) -> dict[str, Any]:
    client_id, _ = _google_client(user_id, start=True)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    state = secrets.token_hex(16)
    url = GOOGLE_AUTH + '?' + urlencode({
        'client_id': client_id, 'redirect_uri': GOOGLE_REDIRECT, 'response_type': 'code',
        'scope': ' '.join(GOOGLE_SCOPES), 'access_type': 'offline', 'prompt': 'consent',
        'code_challenge': challenge, 'code_challenge_method': 'S256', 'state': state})
    _set_pending(user_id, 'gemini', {'state': 'waiting', 'url': url, 'verifier': verifier, 'started': time.time()})
    return sp.status(user_id)


def _post(url: str, *, data: dict[str, Any] | None = None, json_body: Any = None,
          token: str = '') -> dict[str, Any]:
    import httpx
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    try:
        resp = httpx.post(url, data=data, json=json_body, headers=headers, timeout=30)
    except httpx.HTTPError as exc:
        raise LoginError(f"Couldn't reach Google ({type(exc).__name__}).") from None
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400:
        err = body.get('error') if isinstance(body, dict) else None
        detail = (err.get('message') if isinstance(err, dict) else
                  (body.get('error_description') or err) if isinstance(body, dict) else None) or resp.reason_phrase
        raise LoginError(f'Google said: {detail}', ) from None
    return body if isinstance(body, dict) else {}


def _email_of(id_token: Any) -> str:
    try:
        part = str(id_token).split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
        return str(claims.get('email') or '')
    except (IndexError, ValueError, TypeError):
        return ''


def _creds(got: dict[str, Any], old: dict[str, Any] | None = None) -> dict[str, Any]:
    """Google's token answer -> the oauth_creds.json Gemini CLI reads."""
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
    if not item or not item.get('verifier'):
        raise LoginError('Start the Google sign-in again: the last one ran out.')
    text = ''.join(str(code or '').split())
    if not text or len(text) > 512:
        raise LoginError("Paste the code Google showed after you signed in.")
    client_id, client_secret = _google_client(user_id, start=True)
    got = _post(GOOGLE_TOKEN, data={'code': text, 'client_id': client_id,
                                    'client_secret': client_secret, 'redirect_uri': GOOGLE_REDIRECT,
                                    'grant_type': 'authorization_code', 'code_verifier': item['verifier']})
    if not got.get('refresh_token') or not got.get('access_token'):
        raise LoginError("Google didn't give a lasting sign-in. Start again and allow every permission asked.")
    creds = _creds(got)
    _set_pending(user_id, 'gemini', None)
    sp.store(user_id, 'gemini', json.dumps(creds), hint=_email_of(got.get('id_token')))
    return sp.status(user_id)


def google_access(user_id: Any) -> str:
    """A working access token for the person's Gemini CLI sign-in, renewed
    (and kept) when it has run out. Google's refresh token doesn't change."""
    with _renew_lock(_owner(user_id) + ':gemini'):
        value = sp.token(user_id, 'gemini')
        if not value:
            raise LoginError('No Gemini CLI sign-in is saved for the sandbox.')
        creds = json.loads(value)
        if creds.get('access_token') and float(creds.get('expiry_date') or 0) / 1000 > time.time() + 120:
            return str(creds['access_token'])
        version = sp.version(user_id, 'gemini')
        client_id, client_secret = _google_client(user_id)
        try:
            got = _post(GOOGLE_TOKEN, data={'refresh_token': creds.get('refresh_token'), 'client_id': client_id,
                                            'client_secret': client_secret, 'grant_type': 'refresh_token'})
        except LoginError as exc:
            if 'invalid_grant' in str(exc).lower() or 'expired or revoked' in str(exc).lower():
                sp.note_problem(user_id, 'gemini', 'Google no longer accepts this Gemini CLI sign-in. Sign in '
                                'again in Settings, Models and keys, Coding agent CLIs.', expect=version)
            raise
        creds = _creds(got, creds)
        sp.store(user_id, 'gemini', json.dumps(creds), expect=version)
        return str(creds['access_token'])


def gemini_quota(user_id: Any) -> dict[str, Any]:
    """The person's Gemini CLI plan (tier) and per-model daily quota, as Code
    Assist reports them to Gemini CLI itself."""
    token = google_access(user_id)
    load = _post(f'{CODE_ASSIST}:loadCodeAssist', json_body={'metadata': CODE_ASSIST_META}, token=token)
    project = load.get('cloudaicompanionProject')
    if isinstance(project, dict):
        project = project.get('id')
    tier = (load.get('paidTier') or {}).get('name') or (load.get('currentTier') or {}).get('name') or ''
    if not project:
        return {'plan': tier, 'buckets': [], 'error': 'Gemini CLI has to run once in the sandbox before its '
                'limits can be read.'}
    quota = _post(f'{CODE_ASSIST}:retrieveUserQuota', json_body={'project': project}, token=token)
    buckets = quota.get('buckets') if isinstance(quota.get('buckets'), list) else []
    return {'plan': tier, 'buckets': [b for b in buckets if isinstance(b, dict)]}
