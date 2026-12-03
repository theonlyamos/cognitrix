"""Plan sign-ins for the coding agent CLIs in a person's sandbox computer.

By default the sandbox's Coding Agent runs each CLI on the person's saved API
key (``sandbox_work.cli_env``). A person on a Claude plan can instead save a
long-lived Claude Code sign-in token (``claude setup-token``, run on any
computer or in the sandbox's terminal). When one is saved:

* Claude Code in the sandbox runs on that plan (``CLAUDE_CODE_OAUTH_TOKEN``,
  and no API key, which would win over it);
* the token reaches the container only as a placeholder: the key proxy fills
  the real value in for Anthropic's API host alone, like the API keys;
* its plan limits are read from inside the sandbox, per person, with Claude
  Code's own ``get_usage`` request (``cognitrix/usage/harness_limits.py``), so
  they show on a shared server too.

The tokens are sealed at rest (``common/secret_box.py``) in
``<workdir>/sandbox-plans.json``, one entry per person.
"""
from __future__ import annotations

import json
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


def save(user_id: Any, cli: str, raw_token: Any) -> dict[str, Any]:
    from cognitrix.common.secret_box import seal
    token = clean_token(cli, raw_token)
    with _LOCK:
        data = _read()
        mine = data.get(person_key(user_id)) if isinstance(data.get(person_key(user_id)), dict) else {}
        mine[cli] = {'v': seal(token), 'hint': token[-4:],
                     'saved_at': datetime.now(UTC).isoformat()}
        data[person_key(user_id)] = mine
        _write(data)
    return status(user_id)


def remove(user_id: Any, cli: str) -> dict[str, Any]:
    with _LOCK:
        data = _read()
        mine = data.get(person_key(user_id))
        if isinstance(mine, dict) and mine.pop(cli, None) is not None:
            if mine:
                data[person_key(user_id)] = mine
            else:
                data.pop(person_key(user_id), None)
            _write(data)
    # Readings from a plan that's no longer used here would only mislead.
    from cognitrix.usage import harness_limits
    harness_limits.forget(HARNESS_OF.get(cli, ''), owner=person_key(user_id))
    return status(user_id)


def _entry(user_id: Any, cli: str) -> dict[str, Any] | None:
    mine = _read().get(person_key(user_id))
    entry = mine.get(cli) if isinstance(mine, dict) else None
    return entry if isinstance(entry, dict) and isinstance(entry.get('v'), str) else None


def token(user_id: Any, cli: str) -> str:
    """The saved token, unsealed ('' when none)."""
    from cognitrix.common.secret_box import unseal_or_empty
    entry = _entry(user_id, cli)
    return unseal_or_empty(entry['v']) if entry else ''


def has(user_id: Any, cli: str) -> bool:
    return bool(token(user_id, cli)) if user_id is not None else False


def env(user_id: Any, cli: str) -> dict[str, str]:
    """The plan sign-in for one CLI run in the sandbox, as a hidden value (a
    placeholder in the container; the key proxy fills the real token in for
    the provider's API host only). Empty when the person saved none."""
    if user_id is None or cli not in PLAN_SIGNINS:
        return {}
    value = token(user_id, cli)
    if not value:
        return {}
    from cognitrix.common.key_proxy import HiddenValue
    var, hosts, _ = PLAN_SIGNINS[cli]
    return {var: HiddenValue(value, hosts, var)}


def status(user_id: Any) -> dict[str, Any]:
    """What the Settings page shows: which CLIs have a sign-in (never the value)."""
    out = {}
    for cli, (_var, _hosts, harness_key) in PLAN_SIGNINS.items():
        entry = _entry(user_id, cli)
        out[cli] = {'harness': harness_key, 'saved': bool(entry),
                    'hint': (entry or {}).get('hint') or '', 'saved_at': (entry or {}).get('saved_at')}
    return {'clis': out}


def owners_with(cli: str) -> list[str]:
    """Person keys with a sign-in saved for ``cli``."""
    return [k for k, v in _read().items() if isinstance(v, dict) and isinstance(v.get(cli), dict)]
