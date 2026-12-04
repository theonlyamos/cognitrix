"""Plan sign-ins for the coding agent CLIs in a person's sandbox computer.

By default the sandbox's Coding Agent runs each CLI on the person's saved API
key (``sandbox_work.cli_env``). A person on a Claude plan can instead save a
long-lived Claude Code sign-in token (``claude setup-token``, run on any
computer or in the sandbox's terminal). When one is saved:

* Claude Code in the sandbox runs on that plan (``CLAUDE_CODE_OAUTH_TOKEN``,
  and no API key, which would win over it);
* the token reaches the container only as a placeholder: the key proxy fills
  the real value in for Anthropic's API host alone, even when "Hide keys from
  the computer" is off (plan tokens are always hidden); any API key or other
  Anthropic sign-in variable is dropped from that command's environment;
* its plan limits are read from inside the sandbox, per person, with Claude
  Code's own ``get_usage`` request (``cognitrix/usage/harness_limits.py``), so
  they show on a shared server too.

Codex and Gemini CLI sign in another way (``common/sandbox_plan_logins.py``):

* Codex signs in with ChatGPT by device code, run in the sandbox by Codex's
  own app-server (as a user of its own, never an agent's); Gemini CLI signs
  in with Google: the person opens Google's page and pastes the code it shows
  back into Settings. Cognitrix keeps the one copy of each sign-in.
* A run never gets the real sign-in. It gets a CLI folder of its own
  (``CODEX_HOME``/``GEMINI_CLI_HOME`` under ``~/.cognitrix-plans``, linked to
  the agent's own settings, sessions and history, so the agent's terminal
  login is never touched) whose sign-in file holds placeholders made for
  that run (key_proxy.PlanRef). The key proxy fills the current access token
  in for the provider's hosts, and answers the CLI's renewals itself:
  Cognitrix renews the saved sign-in once, however many runs ask, so a
  ChatGPT refresh token (which changes on every renewal) is never lost to a
  run that overlapped another, was killed, or ran on another desktop.
* The folder goes when the run ends; one left by a killed run holds only
  placeholders (which stop working a few hours after it started) and is
  swept by the next run.

The sign-ins are sealed at rest (``common/secret_box.py``) in
``<workdir>/sandbox-plans.json``, one entry per person.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class PlanSpec:
    harness: str  # its key in providers/harness.py
    kind: str  # 'token' (pasted), 'codex' (device code), 'google' (pasted code)
    label: str
    var: str = ''  # 'token': the variable it goes in
    hosts: tuple[str, ...] = ()  # 'token': the only hosts it may go to
    file: str = ''  # 'codex'/'google': where the CLI reads it, under $HOME


PLAN_SIGNINS = {
    'claude': PlanSpec('claude-code', 'token', 'Claude Code', 'CLAUDE_CODE_OAUTH_TOKEN', ('api.anthropic.com',)),
    'codex': PlanSpec('codex', 'codex', 'Codex', file='.codex/auth.json'),
    'gemini': PlanSpec('gemini-cli', 'google', 'Gemini CLI', file='.gemini/oauth_creds.json'),
}
HARNESS_OF = {cli: spec.harness for cli, spec in PLAN_SIGNINS.items()}
SANDBOX_OF = {spec.harness: cli for cli, spec in PLAN_SIGNINS.items()}
# Where (under $HOME in the sandbox) runs get their own CLI folders, and
# Codex's sign-in is made.
PLANS_DIR = '.cognitrix-plans'
# The hosts a run's access token is filled in for, and where it renews.
ACCESS_HOSTS = {
    'codex': ('chatgpt.com', '*.chatgpt.com'),
    'gemini': ('cloudcode-pa.googleapis.com', 'oauth2.googleapis.com', 'www.googleapis.com'),
}
REFRESH_HOSTS = {'codex': ('auth.openai.com',), 'gemini': ('oauth2.googleapis.com',)}
# Stand-ins in a run's sign-in file, swapped for that run's placeholders in the sandbox.
ACCESS_MARK, REFRESH_MARK = '__COGNITRIX_ACCESS__', '__COGNITRIX_REFRESH__'

# What `claude setup-token` prints: sk-ant-oat01-... (one line, no spaces).
_CLAUDE_TOKEN = re.compile(r'^sk-ant-oat\d{2}-[A-Za-z0-9_\-]{20,400}$')
MAX_TOKEN = 600

_LOCK = threading.Lock()
logger = logging.getLogger('cognitrix.log')


class PlanSignInError(ValueError):
    pass


def _file() -> Path:
    from cognitrix.config import settings
    return Path(settings.workdir) / 'sandbox-plans.json'


def _read() -> dict[str, Any]:
    try:
        data = json.loads(_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict[str, Any]) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.sandbox-plans.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, indent=1)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def person_key(user_id: Any) -> str:
    """The same per-person key the sandbox itself uses."""
    from cognitrix.computer.sandbox.client import user_key
    return user_key(user_id)


def clean_token(cli: str, raw: Any) -> str:
    if cli not in PLAN_SIGNINS:
        raise PlanSignInError(f'{cli} has no plan sign-in for the sandbox.')
    if PLAN_SIGNINS[cli].kind != 'token':
        raise PlanSignInError(f'{PLAN_SIGNINS[cli].label} signs in from Settings, Models and keys, Coding agent CLIs, '
                              'with its Sign in button.')
    token = ''.join(str(raw or '').split())  # a pasted token can carry line breaks
    if not token:
        raise PlanSignInError('Paste the token first.')
    if len(token) > MAX_TOKEN or not _CLAUDE_TOKEN.match(token):
        raise PlanSignInError("That doesn't look like a Claude Code sign-in token. Run `claude setup-token` and "
                              'paste the line that starts with sk-ant-oat.')
    return token


class UnreadableSignIn(PlanSignInError):
    """A saved sign-in that can't be decrypted (restored with another key).
    Never quietly replaced by the API key: that would bill the API instead."""


def _forget_on_proxy(user_id: Any, value: str) -> None:
    """Stop the key proxy filling in an old token: a CLI still running with
    its placeholder can't keep using a removed or replaced sign-in."""
    if not value or not value.startswith('sk-ant-'):
        return  # only pasted tokens go through the proxy
    try:
        from cognitrix.common.key_proxy import get_proxy
        get_proxy().forget_value(person_key(user_id), value)
    except Exception:
        logger.debug("Couldn't drop the old token from the key proxy", exc_info=True)


def _forget_runs(user_id: Any, cli: str) -> None:
    """Runs of an old sign-in stop working at once (their placeholders were
    tied to it anyway: this frees them)."""
    if PLAN_SIGNINS.get(cli) is None or PLAN_SIGNINS[cli].kind == 'token':
        return
    try:
        from cognitrix.common.key_proxy import get_proxy
        get_proxy().forget_plan(person_key(user_id), cli)
    except Exception:
        logger.debug("Couldn't drop old runs' placeholders from the key proxy", exc_info=True)


def save(user_id: Any, cli: str, raw_token: Any) -> dict[str, Any]:
    """Save a pasted sign-in token (Claude Code's setup-token)."""
    token_value = clean_token(cli, raw_token)
    store(user_id, cli, token_value, hint=token_value[-4:])
    return status(user_id)


def store(user_id: Any, cli: str, value: str, *, hint: str = '', meta: dict[str, Any] | None = None,
          expect: str | None = None, replace: str | None = None) -> bool:
    """Seal and save one CLI's sign-in. ``expect``: a renewal of the sign-in
    saved as this version; dropped when that one was removed or replaced
    meanwhile, and it keeps the version (the same account, so the readings
    stay). ``replace``: a new sign-in made while the one saved as this
    version ('' none) was there; dropped when that changed meanwhile.
    Returns whether it was saved."""
    import uuid

    from cognitrix.common.secret_box import seal
    renewal = expect is not None
    old = '' if renewal else _token_or_empty(user_id, cli)
    with _LOCK:
        data = _read()
        mine = data.get(person_key(user_id)) if isinstance(data.get(person_key(user_id)), dict) else {}
        current = mine.get(cli) if isinstance(mine.get(cli), dict) else None
        if renewal and (current is None or str(current.get('version') or '') != expect):
            return False
        if replace is not None and str((current or {}).get('version') or '') != replace:
            return False
        entry = {**(current if renewal and current else {}), **(meta or {}), 'v': seal(value),
                 'version': expect if renewal else uuid.uuid4().hex[:12]}
        entry.pop('error', None)
        if not renewal:
            entry.update(hint=hint, saved_at=datetime.now(UTC).isoformat())
        elif hint:
            entry['hint'] = hint
        mine[cli] = entry
        data[person_key(user_id)] = mine
        _write(data)
    if renewal:
        return True
    if old and old != value:
        _forget_on_proxy(user_id, old)
    _forget_runs(user_id, cli)
    # A new sign-in may be another account: read its limits afresh.
    from cognitrix.usage import harness_limits
    harness_limits.forget(HARNESS_OF[cli], owner=person_key(user_id))
    return True


def note_problem(user_id: Any, cli: str, message: str, *, expect: str) -> None:
    """Say on the saved sign-in why it stopped working (a renewal refused)."""
    with _LOCK:
        data = _read()
        mine = data.get(person_key(user_id))
        entry = mine.get(cli) if isinstance(mine, dict) else None
        if isinstance(entry, dict) and str(entry.get('version') or '') == expect:
            entry['error'] = message[:300]
            _write(data)


def remove(user_id: Any, cli: str) -> dict[str, Any]:
    if PLAN_SIGNINS.get(cli) is not None and PLAN_SIGNINS[cli].kind != 'token':
        try:  # a sign-in under way would otherwise save itself after this
            from cognitrix.common import sandbox_plan_logins
            sandbox_plan_logins.cancel(user_id, cli)
        except Exception:
            logger.debug("Couldn't cancel a plan sign-in", exc_info=True)
    old = _token_or_empty(user_id, cli)
    with _LOCK:
        data = _read()
        mine = data.get(person_key(user_id))
        if isinstance(mine, dict) and mine.pop(cli, None) is not None:
            if mine:
                data[person_key(user_id)] = mine
            else:
                data.pop(person_key(user_id), None)
            _write(data)
    _forget_on_proxy(user_id, old)
    _forget_runs(user_id, cli)
    # Readings from a plan that's no longer used here would only mislead.
    from cognitrix.usage import harness_limits
    harness_limits.forget(HARNESS_OF.get(cli, ''), owner=person_key(user_id))
    return status(user_id)


def purge(user_id: Any) -> None:
    """Everything kept for a person who is removed: tokens, readings, proxy entries."""
    try:
        from cognitrix.common import sandbox_plan_logins
        sandbox_plan_logins.forget_person(user_id)
    except Exception:
        logger.debug("Couldn't drop a pending plan sign-in", exc_info=True)
    for cli in PLAN_SIGNINS:
        try:
            remove(user_id, cli)
        except Exception:
            logger.debug("Couldn't purge a sandbox plan sign-in", exc_info=True)
    try:
        from cognitrix.common.key_proxy import get_proxy
        get_proxy().forget_person(person_key(user_id))
    except Exception:
        pass


def _entry(user_id: Any, cli: str) -> dict[str, Any] | None:
    mine = _read().get(person_key(user_id))
    entry = mine.get(cli) if isinstance(mine, dict) else None
    return entry if isinstance(entry, dict) and isinstance(entry.get('v'), str) else None


def read(user_id: Any, cli: str) -> tuple[str, str]:
    """The saved sign-in and its version, read together ('', '' when none),
    so a renewal is always tied to the sign-in it renews. Raises
    UnreadableSignIn when one is saved but can't be decrypted."""
    from cognitrix.common.secret_box import SecretBoxError, unseal
    entry = _entry(user_id, cli)
    if not entry:
        return '', ''
    try:
        value = unseal(entry['v'])
    except SecretBoxError:
        value = ''
    if not value:
        raise UnreadableSignIn(f"Your saved {PLAN_SIGNINS[cli].label} plan sign-in for the sandbox can't be read any "
                               "more (the server's encryption key changed). Sign in again in Settings, Models and "
                               'keys, Coding agent CLIs, or remove it to use the API key.')
    return value, str(entry.get('version') or entry.get('saved_at') or '')


def token(user_id: Any, cli: str) -> str:
    """The saved token ('' when none). Raises UnreadableSignIn when one is
    saved but can't be decrypted."""
    return read(user_id, cli)[0]


def _token_or_empty(user_id: Any, cli: str) -> str:
    try:
        return token(user_id, cli)
    except UnreadableSignIn:
        return ''


def meta(user_id: Any, cli: str) -> dict[str, Any]:
    """What's kept beside a sign-in (never the secret)."""
    entry = _entry(user_id, cli) or {}
    return {k: v for k, v in entry.items() if k != 'v'}


def version(user_id: Any, cli: str) -> str:
    """Which saved sign-in this is: changes on every save."""
    entry = _entry(user_id, cli)
    return str((entry or {}).get('version') or (entry or {}).get('saved_at') or '') if entry else ''


def has(user_id: Any, cli: str) -> bool:
    """A sign-in is saved (readable or not: an unreadable one still means
    "use the plan", never a quiet switch to the API key)."""
    return user_id is not None and _entry(user_id, cli) is not None


class PlanFile(str):
    """A run's sign-in file for one CLI (base64), with ACCESS_MARK and
    REFRESH_MARK where its tokens go: the command swaps them for this run's
    placeholders (in the variables ``access_var``/``refresh_var``) and puts
    the file in a CLI folder of the run's own (``files_script``). Nothing
    secret: the real tokens stay in Cognitrix."""

    cli: str
    access_var: str
    refresh_var: str

    def __new__(cls, value: str, *, cli: str, access_var: str = '', refresh_var: str = '') -> PlanFile:
        obj = super().__new__(cls, value)
        obj.cli = cli
        obj.access_var = access_var
        obj.refresh_var = refresh_var
        return obj

    def __reduce__(self):
        return (_plan_file, (str(self), self.cli, self.access_var, self.refresh_var))


def _plan_file(value: str, cli: str, access_var: str = '', refresh_var: str = '') -> PlanFile:
    return PlanFile(value, cli=cli, access_var=access_var, refresh_var=refresh_var)


def plan_var(cli: str) -> str:
    return f'COGNITRIX_PLAN_{cli.upper()}'


def _run_file(cli: str, value: str) -> dict[str, Any]:
    """The sign-in file a run gets: the saved one with its tokens marked."""
    data = json.loads(value)
    if cli == 'codex':
        tokens = dict(data.get('tokens') or {})
        tokens.update(access_token=ACCESS_MARK, refresh_token=REFRESH_MARK)
        # Just renewed, as far as Codex knows: it renews again only when
        # ChatGPT turns the token down, and that renewal comes to Cognitrix.
        now = datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        return {**{k: v for k, v in data.items() if k != 'tokens'}, 'tokens': tokens, 'last_refresh': now}
    out = {k: data[k] for k in ('scope', 'token_type', 'expiry_date') if k in data}
    out.update(access_token=ACCESS_MARK, refresh_token=REFRESH_MARK)
    return out


def plan_field(user_id: Any, cli: str, field: str, version: str) -> str:
    """The real value behind a run's placeholder (key_proxy.PlanRef), from the
    sign-in saved now, only while it is still the one the run started with."""
    try:
        value, saved = read(user_id, cli)
    except UnreadableSignIn:
        return ''
    if not value or saved != version:
        return ''
    try:
        data = json.loads(value)
    except ValueError:
        return ''
    tokens = data.get('tokens') if cli == 'codex' else data
    key = {'access': 'access_token', 'refresh': 'refresh_token'}.get(field, '')
    got = tokens.get(key) if isinstance(tokens, dict) and key else ''
    return str(got or '')


def env(user_id: Any, cli: str) -> dict[str, str]:
    """The plan sign-in for one CLI run in the sandbox. Claude Code: a hidden
    value (a placeholder in the container; the key proxy fills the real token
    in for the provider's API host only, even when hiding keys is off).
    Codex, Gemini CLI: the run's sign-in file and its own placeholders.
    Empty when the person saved none; UnreadableSignIn when the saved one
    can't be read."""
    if user_id is None or cli not in PLAN_SIGNINS:
        return {}
    value, saved = read(user_id, cli)
    if not value:
        return {}
    spec = PLAN_SIGNINS[cli]
    from cognitrix.common.key_proxy import PlanRef, PlanValue
    if spec.kind == 'token':
        return {spec.var: PlanValue(value, spec.hosts, spec.var, cli=cli)}
    import base64
    import secrets
    nonce = secrets.token_hex(8)
    var = plan_var(cli)
    access, refresh = f'{var}_ACCESS', f'{var}_REFRESH'
    out: dict[str, str] = {
        var: PlanFile(base64.b64encode(json.dumps(_run_file(cli, value)).encode()).decode(), cli=cli,
                      access_var=access, refresh_var=refresh),
        access: PlanRef(owner=user_id, cli=cli, field='access', version=saved, hosts=ACCESS_HOSTS[cli],
                        nonce=nonce),
        refresh: PlanRef(owner=user_id, cli=cli, field='refresh', version=saved, hosts=REFRESH_HOSTS[cli],
                         nonce=nonce),
    }
    if cli == 'gemini':
        out['GOOGLE_GENAI_USE_GCA'] = 'true'
    return out


# Each CLI's own folder (under $HOME), what a run's folder doesn't take from
# it (the run writes its own), and the folders made first so that what the
# CLI keeps in them (sessions, chats) lands in the agent's own folder.
_CLI_HOME = {
    'codex': ('.codex', ('auth.json', 'config.toml'), ('sessions', 'archived_sessions', 'log')),
    'gemini': ('.gemini', ('oauth_creds.json', 'settings.json', 'google_accounts.json'), ('tmp', 'history')),
}
# Gemini CLI's own settings, with the sign-in set to Google (its settings may
# carry comments; when they can't be read they're used as they are, and
# GOOGLE_GENAI_USE_GCA still picks the Google sign-in).
_GEMINI_SETTINGS = r"""
import json, re, shutil, sys
src, dst = sys.argv[1], sys.argv[2]
try:
    text = open(src, encoding='utf-8').read()
except OSError:
    text = '{}'
try:
    data = json.loads(re.sub(r'(?m)^\s*//.*$', '', text) or '{}')
    if not isinstance(data, dict):
        raise ValueError
except ValueError:
    shutil.copyfile(src, dst)
    sys.exit(0)
data.setdefault('security', {}).setdefault('auth', {})['selectedType'] = 'oauth-personal'
if 'selectedAuthType' in data:
    data['selectedAuthType'] = 'oauth-personal'
with open(dst, 'w', encoding='utf-8') as fh:
    json.dump(data, fh, indent=2)
"""


def files_script(env: dict[str, Any]) -> tuple[str, str]:
    """Shell to give a command's CLI a folder of its own for the plan sign-in
    (taking the sign-in's variables out of its environment), and to remove
    it after.

    The folder is ``~/.cognitrix-plans/<cli>-run-<pid>``: the sign-in file
    (with this run's placeholders) and the CLI's settings are its own; all
    else links to the agent's own ``~/.codex`` or ``~/.gemini`` (sessions,
    history, instructions), so the agent's terminal login is never touched.
    Several runs can overlap; folders of runs that were killed (only
    placeholders in them) are swept by the next one."""
    import shlex
    before, after = [], []
    for var, value in env.items():
        if not isinstance(value, PlanFile) or value.cli not in _CLI_HOME or not var.isidentifier():
            continue
        if not value.access_var.isidentifier() or not value.refresh_var.isidentifier():
            continue
        cli = value.cli
        own, skip, folders = _CLI_HOME[cli]
        label = PLAN_SIGNINS[cli].label
        runs = f'"$HOME"/{PLANS_DIR}'
        home = f'{runs}/{cli}-run-$$'
        inner = home if cli == 'codex' else f'{home}/{own}'
        src = f'"$HOME"/{own}'
        name = PLAN_SIGNINS[cli].file.rsplit('/', 1)[-1]
        if cli == 'codex':
            settings = (f'{{ echo \'cli_auth_credentials_store = "file"\'; [ ! -f {src}/config.toml ] || '
                        f'grep -v \'^[[:space:]]*cli_auth_credentials_store[[:space:]]*=\' {src}/config.toml; true; }} '
                        f'> {inner}/config.toml')
            export = f'export CODEX_HOME={home}\n'
        else:
            settings = f'python3 -c {shlex.quote(_GEMINI_SETTINGS)} {src}/settings.json {inner}/settings.json'
            export = f'export GEMINI_CLI_HOME={home}\n'
        before.append(
            f'for __cgx_d in {runs}/{cli}-run-*; do [ -d "$__cgx_d" ] || continue; '
            f'kill -0 "${{__cgx_d##*-}}" 2>/dev/null || rm -rf "$__cgx_d"; done\n'
            f'( umask 077 && mkdir -p {src} {inner} && (cd {src} && mkdir -p {" ".join(folders)}) && '
            f'for __cgx_f in {src}/* {src}/.[!.]*; do [ -e "$__cgx_f" ] || continue; '
            f'case "${{__cgx_f##*/}}" in {"|".join(skip)}) continue;; esac; ln -s "$__cgx_f" {inner}/; done && '
            f'{settings} && printf %s "${var}" | base64 -d | '
            f'sed -e "s|{ACCESS_MARK}|${value.access_var}|g" -e "s|{REFRESH_MARK}|${value.refresh_var}|g" '
            f'> {inner}/{name} ) || {{ echo "Could not set up the {label} plan sign-in." >&2; exit 1; }}\n'
            f'unset {var} {value.access_var} {value.refresh_var}\n{export}')
        after.append(f'rm -rf {home}\n')
    return ''.join(before), ''.join(after)


# Variables that would make a CLI use something other than the plan (an API
# key wins over a plan sign-in; the others send it elsewhere).
COMPETING = {
    'claude': ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_USE_BEDROCK',
               'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY'),
    'codex': ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL', 'CODEX_HOME'),
    'gemini': ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GENAI_USE_VERTEXAI', 'GOOGLE_GEMINI_BASE_URL',
               'GOOGLE_CLOUD_ACCESS_TOKEN', 'GOOGLE_APPLICATION_CREDENTIALS', 'GEMINI_CLI_HOME',
               'GEMINI_FORCE_ENCRYPTED_FILE_STORAGE'),
}


def competing_for(env: dict[str, Any]) -> list[str]:
    """Variables that must not reach a command carrying a plan sign-in."""
    from cognitrix.common.key_proxy import PlanValue
    clis = {v.cli for v in env.values() if isinstance(v, PlanValue | PlanFile)}
    return sorted({name for cli in clis for name in COMPETING.get(cli, ()) if name.isidentifier()})


def without_competing(env: dict[str, Any]) -> dict[str, Any]:
    """The final environment of a sandbox command: when it carries a plan
    sign-in, every variable that would win over it is dropped."""
    drop = set(competing_for(env))
    return {k: v for k, v in env.items() if k not in drop} if drop else env


def status(user_id: Any) -> dict[str, Any]:
    """What the Settings page shows: which CLIs have a sign-in (never the value),
    any sign-in under way, and whether keys reach the sandbox hidden."""
    from cognitrix.common import sandbox_plan_logins
    from cognitrix.common.key_proxy import hiding_enabled
    out = {}
    for cli, spec in PLAN_SIGNINS.items():
        entry = _entry(user_id, cli)
        unreadable = False
        if entry:
            try:
                token(user_id, cli)
            except UnreadableSignIn:
                unreadable = True
        row = {'harness': spec.harness, 'kind': spec.kind, 'saved': bool(entry), 'unreadable': unreadable,
               'hint': (entry or {}).get('hint') or '', 'saved_at': (entry or {}).get('saved_at'),
               'plan': (entry or {}).get('plan') or '', 'problem': (entry or {}).get('error') or ''}
        if spec.kind != 'token':
            row['login'] = sandbox_plan_logins.pending(user_id, cli)
        out[cli] = row
    # Claude Code's token always goes through the key proxy; other keys only when this is on.
    return {'clis': out, 'hiding': hiding_enabled()}
