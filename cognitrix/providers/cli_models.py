"""The models each coding agent CLI says it can use, for the model pickers.

Asked from the CLI installed on this computer, with its own sign-in:
- Codex: ``model/list`` in ``codex app-server``.
- OpenCode: ``opencode models``.
- Antigravity: ``agy models``.
- GitHub Copilot CLI: the models its ACP session offers (``copilot --acp``);
  the look-up session is closed again.
Claude Code has no list command: live_models uses the Anthropic list for it.

A list belongs to the CLI's binary and its sign-in (``identity``): an update,
another profile or a sign-out asks again. Every call raises when the CLI is
missing, signed out or says nothing usable; the picker then keeps its
built-in list. The CLI is started only where this engine may run host
processes for the person asking (routes/providers.py checks first).
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# A first run can be slow (an update check, a virus scan on Windows); pickers
# show the last list meanwhile, so waiting longer costs nothing.
TIMEOUT = 60


class NotListed(RuntimeError):
    """The CLI can't say which models it has (missing, signed out, no such command)."""


def program(key: str) -> str:
    from cognitrix.providers import harness

    found = harness.find_program(key)
    if not found:
        spec = harness.get_harness(key)
        label = spec.label if spec is not None else key
        raise NotListed(f'{label} is not installed here')
    return found


# ── which sign-in a list belongs to ──────────────────────────────────────


def _home(env_name: str, *default: str) -> Path:
    value = os.environ.get(env_name)
    return Path(value).expanduser() if value else Path.home().joinpath(*default)


def _xdg(env_name: str, *default: str) -> Path:
    value = os.environ.get(env_name)
    return Path(value).expanduser() if value else Path.home().joinpath(*default)


def _sign_in_files(key: str) -> tuple[list[Path], bool]:
    """(files whose change means another account or setup, whether those
    are known to cover the sign-in)."""
    if key == 'codex':
        home = _home('CODEX_HOME', '.codex')
        return [home / 'auth.json', home / 'config.toml'], True
    if key == 'opencode':
        data = _xdg('XDG_DATA_HOME', '.local', 'share') / 'opencode'
        config = _xdg('XDG_CONFIG_HOME', '.config') / 'opencode'
        files = [data / 'auth.json', config / 'opencode.json', config / 'opencode.jsonc']
        if os.environ.get('OPENCODE_CONFIG'):
            files.append(Path(os.environ['OPENCODE_CONFIG']).expanduser())
        return files, True
    if key == 'copilot-cli':
        home = _home('COPILOT_HOME', '.copilot')
        return [home / 'config.json', home / 'auth.json', home / 'apps.json'], True
    # Antigravity: where it keeps its sign-in isn't documented.
    return [], False


# Keys a CLI rewrites on its own (token renewals, timestamps): left out, so
# a renewal is the same account. Matched on the lowercased key.
_VOLATILE = re.compile(r'token|access|refresh|expir|nonce|last_|_at$|^at$|updated|timestamp|session|cache')
# Per file name, the settings that decide which models a CLI offers. Other
# settings (trusted folders, notices, history) don't change the list.
_SETTINGS = {
    'config.toml': ('model_provider', 'model_providers', 'profile', 'profiles', 'preferred_auth_method',
                    'forced_login_method', 'forced_chatgpt_workspace_id', 'chatgpt_base_url', 'oss_provider'),
    'opencode.json': ('provider', 'enabled_providers', 'disabled_providers', 'model'),
    'opencode.jsonc': ('provider', 'enabled_providers', 'disabled_providers', 'model'),
    'config.json': ('logged_in_users', 'last_logged_in_user', 'staff', 'model'),
}


def _jwt_subject(value: str) -> str | None:
    """A JWT's issuer and subject (who it is for), or None when not a JWT."""
    parts = value.split('.')
    if len(parts) != 3 or len(value) < 40:
        return None
    try:
        import base64

        payload = parts[1] + '=' * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, TypeError):
        return None
    if not isinstance(claims, dict):
        return None
    auth = claims.get('https://api.openai.com/auth')
    account = auth.get('chatgpt_account_id') if isinstance(auth, dict) else None
    return f"jwt:{claims.get('iss', '')}:{claims.get('sub', '')}:{account or ''}"


def _steady(value: Any) -> Any:
    """``value`` without what a renewal changes; JWTs become who they're for."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            name = str(k).lower()
            if isinstance(v, str) and _jwt_subject(v):
                out[k] = _jwt_subject(v)
            elif _VOLATILE.search(name) and not isinstance(v, dict | list):
                continue
            else:
                out[k] = _steady(v)
        return out
    if isinstance(value, list):
        return [_steady(v) for v in value]
    if isinstance(value, str):
        return _jwt_subject(value) or value
    return value


def _strip_jsonc(text: str) -> str:
    return re.sub(r'^\s*//.*$', '', text, flags=re.MULTILINE)


def _account_view(path: Path) -> str:
    """What in ``path`` says which account and setup a list is for: a hash of
    it, with token renewals and unrelated settings left out (the whole file
    when it can't be read as JSON or TOML)."""
    import hashlib

    try:
        raw = path.read_bytes()
    except OSError:
        # The same as a file with nothing that matters in it.
        raw = b'{}' if path.suffix != '.toml' else b''
    data: Any = None
    try:
        text = raw.decode('utf-8')
        if path.suffix == '.toml':
            import tomllib

            data = tomllib.loads(text)
        elif path.suffix in ('.json', '.jsonc'):
            data = json.loads(_strip_jsonc(text) if path.suffix == '.jsonc' else text)
    except (ValueError, UnicodeDecodeError):
        data = None
    if isinstance(data, dict):
        keep = _SETTINGS.get(path.name)
        if keep and path.name != 'auth.json':
            data = {k: v for k, v in data.items() if k in keep}
        body = json.dumps(_steady(data), sort_keys=True, default=str).encode()
    else:
        body = raw
    return f'{path}:{hashlib.sha256(body).hexdigest()}'


def identity(key: str) -> tuple[str, bool]:
    """(which install, account and setup a list is for; whether that account
    can be told apart at all). Token renewals and the CLI's own bookkeeping
    leave it the same; another account, profile or provider setup changes it.
    Only hashes, plus OpenCode's provider key variables (hashed by the
    caller, never saved as is)."""
    import hashlib

    path = program(key)
    parts = [str(Path(path).resolve())]
    files, known = _sign_in_files(key)
    parts += [_account_view(f) for f in files]
    if key == 'opencode':
        # OpenCode also lists the providers whose keys are in its environment.
        from cognitrix.common.shell import child_env

        env = child_env()
        parts += sorted(f'{k}={hashlib.sha256(v.encode()).hexdigest()}' for k, v in env.items()
                        if k.endswith(('_API_KEY', '_TOKEN')))
    else:
        from cognitrix.providers import acp_registry

        if acp_registry.is_custom_acp_provider(key):
            spec = acp_registry.get_custom_harness(key)
            if spec is not None and spec.enabled:
                payload = json.dumps(
                    {
                        'args': list(spec.args),
                        'auth_method': spec.auth_method,
                        'env': sorted(spec.env.items()),
                    },
                    sort_keys=True,
                ).encode('utf-8')
                parts.append(f'acp_spec:{hashlib.sha256(payload).hexdigest()}')
    return '\n'.join(parts), known


# ── running the CLI ──────────────────────────────────────────────────────


def _env() -> dict[str, str]:
    from cognitrix.common.shell import child_env

    return child_env()


class _Child:
    """A CLI started for one look-up, in its own process group, with a
    thread reading its stdout lines. ``close`` stops it and anything it
    started, and the reader with it."""

    def __init__(self, argv: list[str], *, stdin: bool, env_extra: dict[str, str] | None = None):
        from cognitrix.common.shell import _group_kwargs

        self._tmp = tempfile.TemporaryDirectory(prefix='cognitrix-models-')
        self.cwd = self._tmp.name
        self.deadline = time.monotonic() + TIMEOUT
        self.lines: queue.Queue = queue.Queue()
        proc_env = _env()
        if env_extra:
            proc_env.update(env_extra)
        self.proc = subprocess.Popen(
            argv, cwd=self.cwd, env=proc_env, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_group_kwargs())
        self.err: list[bytes] = []
        self._reader = threading.Thread(target=self._read, args=(self.proc.stdout, self.lines), daemon=True)
        self._err_reader = threading.Thread(target=self._read, args=(self.proc.stderr, None), daemon=True)
        self._reader.start()
        self._err_reader.start()

    def _read(self, stream: Any, into: queue.Queue | None) -> None:
        try:
            for raw in stream:
                if into is not None:
                    into.put(raw)
                elif sum(len(e) for e in self.err) < 4000:
                    self.err.append(raw)
        except (OSError, ValueError):
            pass
        finally:
            if into is not None:
                into.put(None)

    def line(self) -> bytes | None:
        """The next stdout line, None at the end; NotListed past the deadline."""
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise NotListed('the CLI did not answer in time')
        try:
            return self.lines.get(timeout=left)
        except queue.Empty:
            raise NotListed('the CLI did not answer in time') from None

    def write(self, message: dict[str, Any]) -> None:
        try:
            self.proc.stdin.write((json.dumps(message) + '\n').encode('utf-8'))  # type: ignore[union-attr]
            self.proc.stdin.flush()  # type: ignore[union-attr]
        except (OSError, ValueError) as exc:
            raise NotListed(f'could not write to the CLI: {exc}') from exc

    def errors(self) -> str:
        return b''.join(self.err).decode('utf-8', 'replace').strip()[-300:]

    def close(self) -> None:
        from cognitrix.common.shell import kill_tree

        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        kill_tree(self.proc)
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for reader in (self._reader, self._err_reader):
            reader.join(timeout=2)
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                stream.close()  # type: ignore[union-attr]
            except (OSError, AttributeError):
                pass
        try:
            self._tmp.cleanup()
        except OSError:
            pass


def _run(argv: list[str]) -> str:
    """Run a list command; its whole stdout."""
    child = _Child(argv, stdin=False)
    try:
        out: list[bytes] = []
        while True:
            raw = child.line()
            if raw is None:
                break
            out.append(raw)
        try:
            code = child.proc.wait(timeout=max(0.1, child.deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise NotListed('the CLI did not finish in time') from None
        text = b''.join(out).decode('utf-8', 'replace')
        if code != 0:
            raise NotListed(child.errors() or text.strip()[-300:] or f'exit {code}')
        return text
    finally:
        child.close()


class _Rpc:
    """Newline JSON-RPC with a CLI: one request at a time, each answered
    before the next goes out, all within one deadline."""

    def __init__(self, argv: list[str], *, env_extra: dict[str, str] | None = None):
        self.child = _Child(argv, stdin=True, env_extra=env_extra)
        self._id = 0

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {'jsonrpc': '2.0', 'method': method}
        if params is not None:
            message['params'] = params
        self.child.write(message)

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._id += 1
        want = self._id
        self.child.write({'jsonrpc': '2.0', 'id': want, 'method': method, 'params': params})
        while True:
            raw = self.child.line()
            if raw is None:
                raise NotListed(self.child.errors() or 'the CLI closed before answering')
            try:
                reply = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(reply, dict) or reply.get('id') != want or 'method' in reply:
                continue  # a notification, or a request from the CLI
            if reply.get('error'):
                error = reply['error']
                raise NotListed(str(error.get('message') if isinstance(error, dict) else error)[:300])
            result = reply.get('result')
            return result if isinstance(result, dict) else {}

    def close(self) -> None:
        self.child.close()


def _codex() -> list[tuple[str, str]]:
    rpc = _Rpc([program('codex'), 'app-server'])
    try:
        rpc.request('initialize', {'clientInfo': {'name': 'cognitrix', 'title': 'Cognitrix', 'version': '1'}})
        rpc.notify('initialized')
        result = rpc.request('model/list', {})
    finally:
        rpc.close()
    return [(str(m.get('model') or m.get('id') or ''), str(m.get('displayName') or ''))
            for m in result.get('data') or [] if isinstance(m, dict) and not m.get('hidden')]


def _acp(
    argv: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    auth_method: str = '',
) -> list[tuple[str, str]]:
    """The models an ACP agent offers on a new session (closed again at once)."""
    from cognitrix.providers import acp_protocol

    rpc = _Rpc(argv, env_extra=env_extra)
    try:
        try:
            init = rpc.request('initialize', acp_protocol.build_initialize_params(
                protocol_version=acp_protocol.ACP_V2,
                supports_mcp_over_acp=False,
                supports_elicitation=False,
            ))
            gen = acp_protocol.detect_acp_generation(init)
        except NotListed:
            init = rpc.request('initialize', acp_protocol.build_initialize_params(
                protocol_version=acp_protocol.ACP_V1,
                supports_mcp_over_acp=False,
                supports_elicitation=False,
            ))
            gen = acp_protocol.ACP_V1
        if auth_method:
            caps = acp_protocol.extract_capabilities(init, generation=gen)
            method, params = acp_protocol.auth_request(caps, auth_method)
            rpc.request(method, params)
        opened = rpc.request('session/new', {'cwd': rpc.child.cwd, 'mcpServers': []})
        session = str(opened.get('sessionId') or '')
        caps_obj = init.get('agentCapabilities') or init.get('capabilities') or {}
        session_caps = (
            (caps_obj.get('sessionCapabilities') or caps_obj.get('session') or {})
            if isinstance(caps_obj, dict) else {}
        )
        if session and isinstance(session_caps, dict) and session_caps.get('close') is not None:
            # So the CLI's own session list doesn't fill up with these look-ups.
            try:
                rpc.request('session/close', {'sessionId': session})
            except NotListed:
                pass
    finally:
        rpc.close()
    models, _current = acp_protocol.normalize_session_models(opened)
    return [(m['id'], m.get('name') or '') for m in models]


_SLUG = re.compile(r'^[a-z][a-z0-9._:/-]*[a-z0-9]$', re.IGNORECASE)


def _lines(text: str) -> list[tuple[str, str]]:
    """Model ids from a plain listing, one per line (bullets and notes after the id allowed)."""
    out: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip().lstrip('-*•').strip()
        if not line or line.endswith(':') or line.lower().startswith(('fetching', 'error', 'usage')):
            continue
        first = line.split()[0].rstrip(',')
        if _SLUG.match(first) and (any(ch.isdigit() for ch in first) or '/' in first):
            out.append((first, ''))
    return out


def _rows(found: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """(id, name) in the CLI's own order, first = best: newest-first order for _build."""
    count = len(found)
    return [{'id': model_id, 'name': name, 'created': count - i} for i, (model_id, name) in enumerate(found)]


def fetch(key: str):
    """The CLI's models as a live_models.ModelList."""
    from cognitrix.providers import live_models

    if key == 'codex':
        found, complete = _codex(), True
    elif key == 'opencode':
        found, complete = _lines(_run([program(key), 'models'])), True
    elif key == 'antigravity-cli':
        found, complete = _lines(_run([program(key), 'models'])), False
    elif key == 'copilot-cli':
        found, complete = _acp([program(key), '--acp', '--stdio', '--no-auto-update']), True
    else:
        from cognitrix.providers import acp_registry

        if acp_registry.is_custom_acp_provider(key):
            spec = acp_registry.get_custom_harness(key)
            if spec is None or not spec.enabled:
                raise NotListed(f'{key} is not configured or disabled')
            argv = acp_registry.build_custom_acp_argv(spec, program=program(key))
            found, complete = _acp(argv, env_extra=spec.env, auth_method=spec.auth_method), True
        else:
            raise NotListed(f'{key} has no model list')
    found = [(m.strip(), n) for m, n in found if m and m.strip()]
    if not found:
        raise NotListed(f'{key} listed no models')
    # A CLI's list is all models it runs: no filtering by name.
    return live_models._build(_rows(found), complete=complete, chat_only=False)
