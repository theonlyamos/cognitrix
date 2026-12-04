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
  own app-server. Cognitrix keeps the one main copy of its ``auth.json``. A
  ChatGPT sign-in rotates its refresh token on every renewal, and a renewed
  copy makes every older copy useless, so Cognitrix renews it itself (one
  renewal at a time, days before Codex would) and hands each run a copy
  fresh enough that Codex doesn't renew it mid-run; a copy a run did renew
  comes back (``~/.cognitrix-plans``) and is taken up before the next run.
* Gemini CLI signs in with Google: the person opens Google's page and pastes
  the code it shows back into Settings. Google's refresh tokens don't rotate,
  so each run simply gets a copy, and the server reads the limits itself.
* Both files are refreshed with a secret in the request body, which the key
  proxy can't fill in, so the real file is in the agent's home while the CLI
  runs (written just before, removed right after). Settings says so.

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
# A copy of a sign-in that a run renewed waits here (in the agent's home) for
# the server to take it up: ~/.cognitrix-plans/<cli>-handback.b64.
HANDBACK_DIR = '.cognitrix-plans'
# Gemini CLI: system settings win over the agent's own, so a plan run signs in
# with Google whatever the agent's ~/.gemini/settings.json says.
GEMINI_SYSTEM_SETTINGS = f'{HANDBACK_DIR}/gemini-system-settings.json'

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


def save(user_id: Any, cli: str, raw_token: Any) -> dict[str, Any]:
    """Save a pasted sign-in token (Claude Code's setup-token)."""
    token_value = clean_token(cli, raw_token)
    store(user_id, cli, token_value, hint=token_value[-4:])
    return status(user_id)


def store(user_id: Any, cli: str, value: str, *, hint: str = '', meta: dict[str, Any] | None = None,
          expect: str | None = None) -> bool:
    """Seal and save one CLI's sign-in. ``expect``: a renewal of the sign-in
    saved as this version; dropped when that one was removed or replaced
    meanwhile, and it keeps the version (the same account, so the readings
    stay). Returns whether it was saved."""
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


def token(user_id: Any, cli: str) -> str:
    """The saved token ('' when none). Raises UnreadableSignIn when one is
    saved but can't be decrypted."""
    from cognitrix.common.secret_box import SecretBoxError, unseal
    entry = _entry(user_id, cli)
    if not entry:
        return ''
    try:
        value = unseal(entry['v'])
    except SecretBoxError:
        value = ''
    if not value:
        raise UnreadableSignIn(f"Your saved {PLAN_SIGNINS[cli].label} plan sign-in for the sandbox can't be read any "
                               "more (the server's encryption key changed). Sign in again in Settings, Models and "
                               'keys, Coding agent CLIs, or remove it to use the API key.')
    return value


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
    """A sign-in file's contents (base64) for one sandbox command: the command
    writes it to ``path`` (under $HOME) just before the CLI starts and removes
    it when it ends (sandbox_work.SandboxWork.run). Not a hidden value: the
    CLI renews it with its secret in a request body, which the key proxy
    can't fill in."""

    cli: str
    path: str
    version: str  # the saved sign-in it is a copy of

    def __new__(cls, value: str, *, cli: str, path: str, version: str = '') -> PlanFile:
        obj = super().__new__(cls, value)
        obj.cli = cli
        obj.path = path
        obj.version = version
        return obj

    def __reduce__(self):
        return (_plan_file, (str(self), self.cli, self.path, self.version))


def _plan_file(value: str, cli: str, path: str, version: str = '') -> PlanFile:
    return PlanFile(value, cli=cli, path=path, version=version)


def handback_path(cli: str, version: str) -> str:
    """Where (under the agent's home) a run leaves a sign-in it renewed: named
    by the saved sign-in it was a copy of, so a renewal of a removed or
    replaced sign-in is never taken up."""
    return f'{HANDBACK_DIR}/{cli}-handback-{re.sub(r"[^A-Za-z0-9_-]", "", version) or "none"}.b64'


def plan_var(cli: str) -> str:
    return f'COGNITRIX_PLAN_{cli.upper()}'


def env(user_id: Any, cli: str) -> dict[str, str]:
    """The plan sign-in for one CLI run in the sandbox. Claude Code: a hidden
    value (a placeholder in the container; the key proxy fills the real token
    in for the provider's API host only, even when hiding keys is off).
    Codex, Gemini CLI: the sign-in file, there for the run's length. Empty
    when the person saved none; UnreadableSignIn when the saved one can't be read."""
    if user_id is None or cli not in PLAN_SIGNINS:
        return {}
    value = token(user_id, cli)
    if not value:
        return {}
    spec = PLAN_SIGNINS[cli]
    if spec.kind == 'token':
        from cognitrix.common.key_proxy import PlanValue
        return {spec.var: PlanValue(value, spec.hosts, spec.var, cli=cli)}
    import base64
    out: dict[str, str] = {plan_var(cli): PlanFile(base64.b64encode(value.encode()).decode(), cli=cli,
                                                   path=spec.file, version=version(user_id, cli))}
    if cli == 'gemini':
        out['GOOGLE_GENAI_USE_GCA'] = 'true'
    return out


def files_script(env: dict[str, Any]) -> tuple[str, str]:
    """Shell to put a command's sign-in files in place before it runs (taking
    their variables out of its environment), and to take them away after.

    Several runs of one agent can overlap (they share its home): each one
    marks itself in ``~/.cognitrix-plans/<cli>-runs/<its pid>``, and the file
    is removed only by the last one still running (marks of runs that died
    without cleaning up don't count). A file a run renewed is handed back to
    the server (HANDBACK_DIR) when that run ends."""
    import shlex
    before, after = [], []
    for var, value in env.items():
        if not isinstance(value, PlanFile) or value.cli not in PLAN_SIGNINS or not var.isidentifier():
            continue
        cli = value.cli
        target = '"$HOME"/' + shlex.quote(value.path)
        folder = '"$HOME"/' + shlex.quote(value.path.rsplit('/', 1)[0])
        runs = f'"$HOME"/{HANDBACK_DIR}/{cli}-runs'
        label = PLAN_SIGNINS[cli].label
        mark = f'__cgx_{cli}'
        before.append(
            f'( umask 077 && mkdir -p {folder} {runs} && : > {runs}/$$ && printf %s "${var}" | base64 -d > '
            f'{target}.cgx.$$ && mv -f {target}.cgx.$$ {target} ) || '
            f'{{ echo "Could not set up the {label} plan sign-in." >&2; exit 1; }}\n'
            f'{mark}=$(sha256sum < {target} 2>/dev/null)\nunset {var}\n')
        if cli == 'gemini':
            settings = '{"security": {"auth": {"selectedType": "oauth-personal"}}}'
            before.append(
                f'( umask 007 && printf %s {shlex.quote(settings)} > "$HOME"/{GEMINI_SYSTEM_SETTINGS}.$$ && '
                f'mv -f "$HOME"/{GEMINI_SYSTEM_SETTINGS}.$$ "$HOME"/{GEMINI_SYSTEM_SETTINGS} )\n'
                f'export GEMINI_CLI_SYSTEM_SETTINGS_PATH="$HOME"/{GEMINI_SYSTEM_SETTINGS}\n')
        hand = ''
        if cli != 'gemini':  # Google's refresh token doesn't change: nothing to hand back
            back = f'"$HOME"/{handback_path(cli, value.version)}'
            # Renewed during the run: hand it back, base64 in short lines,
            # readable by the computer's own user (the agent's group).
            hand = (f'if [ -s {target} ] && [ "$(sha256sum < {target} 2>/dev/null)" != "${mark}" ]; then '
                    f'chmod 750 "$HOME"/{HANDBACK_DIR} && base64 < {target} > {back}.$$ && chmod 640 {back}.$$ && '
                    f'mv -f {back}.$$ {back}; fi\n')
        after.append(
            f'rm -f {runs}/$$\n{hand}'
            f'__cgx_left=0; for __cgx_f in {runs}/*; do [ -e "$__cgx_f" ] || continue; '
            f'if kill -0 "${{__cgx_f##*/}}" 2>/dev/null; then __cgx_left=1; else rm -f "$__cgx_f"; fi; done\n'
            f'[ "$__cgx_left" = 1 ] || rm -f {target}\n')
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
