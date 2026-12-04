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

The tokens are sealed at rest (``common/secret_box.py``) in
``<workdir>/sandbox-plans.json``, one entry per person.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# CLI (sandbox key) -> (env var, the hosts it may go to, harness key).
PLAN_SIGNINS = {
    'claude': ('CLAUDE_CODE_OAUTH_TOKEN', ('api.anthropic.com',), 'claude-code'),
}
HARNESS_OF = {cli: spec[2] for cli, spec in PLAN_SIGNINS.items()}
SANDBOX_OF = {spec[2]: cli for cli, spec in PLAN_SIGNINS.items()}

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
    if not value:
        return
    try:
        from cognitrix.common.key_proxy import get_proxy
        get_proxy().forget_value(person_key(user_id), value)
    except Exception:
        logger.debug("Couldn't drop the old token from the key proxy", exc_info=True)


def save(user_id: Any, cli: str, raw_token: Any) -> dict[str, Any]:
    import uuid

    from cognitrix.common.secret_box import seal
    token_value = clean_token(cli, raw_token)
    old = _token_or_empty(user_id, cli)
    with _LOCK:
        data = _read()
        mine = data.get(person_key(user_id)) if isinstance(data.get(person_key(user_id)), dict) else {}
        mine[cli] = {'v': seal(token_value), 'hint': token_value[-4:], 'version': uuid.uuid4().hex[:12],
                     'saved_at': datetime.now(UTC).isoformat()}
        data[person_key(user_id)] = mine
        _write(data)
    if old and old != token_value:
        _forget_on_proxy(user_id, old)
    # A new sign-in may be another account: read its limits afresh.
    from cognitrix.usage import harness_limits
    harness_limits.forget(HARNESS_OF[cli], owner=person_key(user_id))
    return status(user_id)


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
        raise UnreadableSignIn("Your saved Claude Code plan sign-in for the sandbox can't be read any more (the "
                               "server's encryption key changed). Save it again in Settings, Models and keys, "
                               'Coding agent CLIs, or remove it to use the API key.')
    return value


def _token_or_empty(user_id: Any, cli: str) -> str:
    try:
        return token(user_id, cli)
    except UnreadableSignIn:
        return ''


def version(user_id: Any, cli: str) -> str:
    """Which saved sign-in this is: changes on every save."""
    entry = _entry(user_id, cli)
    return str((entry or {}).get('version') or (entry or {}).get('saved_at') or '') if entry else ''


def has(user_id: Any, cli: str) -> bool:
    """A sign-in is saved (readable or not: an unreadable one still means
    "use the plan", never a quiet switch to the API key)."""
    return user_id is not None and _entry(user_id, cli) is not None


def env(user_id: Any, cli: str) -> dict[str, str]:
    """The plan sign-in for one CLI run in the sandbox, as a hidden value (a
    placeholder in the container; the key proxy fills the real token in for
    the provider's API host only, even when hiding keys is off). Empty when
    the person saved none; UnreadableSignIn when the saved one can't be read."""
    if user_id is None or cli not in PLAN_SIGNINS:
        return {}
    value = token(user_id, cli)
    if not value:
        return {}
    from cognitrix.common.key_proxy import PlanValue
    var, hosts, _ = PLAN_SIGNINS[cli]
    return {var: PlanValue(value, hosts, var, cli=cli)}


# Variables that would make Claude Code use something other than the plan
# (an API key wins over CLAUDE_CODE_OAUTH_TOKEN; the others send it elsewhere).
COMPETING = {
    'claude': ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_USE_BEDROCK',
               'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY'),
}


def competing_for(env: dict[str, Any]) -> list[str]:
    """Variables that must not reach a command carrying a plan sign-in."""
    from cognitrix.common.key_proxy import PlanValue
    clis = {v.cli for v in env.values() if isinstance(v, PlanValue)}
    return sorted({name for cli in clis for name in COMPETING.get(cli, ()) if name.isidentifier()})


def without_competing(env: dict[str, Any]) -> dict[str, Any]:
    """The final environment of a sandbox command: when it carries a plan
    sign-in, every variable that would win over it is dropped."""
    drop = set(competing_for(env))
    return {k: v for k, v in env.items() if k not in drop} if drop else env


def status(user_id: Any) -> dict[str, Any]:
    """What the Settings page shows: which CLIs have a sign-in (never the value),
    and whether keys reach the sandbox hidden."""
    from cognitrix.common.key_proxy import hiding_enabled
    out = {}
    for cli, (_var, _hosts, harness_key) in PLAN_SIGNINS.items():
        entry = _entry(user_id, cli)
        unreadable = False
        if entry:
            try:
                token(user_id, cli)
            except UnreadableSignIn:
                unreadable = True
        out[cli] = {'harness': harness_key, 'saved': bool(entry), 'unreadable': unreadable,
                    'hint': (entry or {}).get('hint') or '', 'saved_at': (entry or {}).get('saved_at')}
    # Plan tokens always go through the key proxy; other keys only when this is on.
    return {'clis': out, 'hiding': hiding_enabled()}
