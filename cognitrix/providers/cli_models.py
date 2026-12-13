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
        raise NotListed(f'{harness.HARNESSES[key].label} is not installed here')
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


def _stamp(path: Path) -> str:
    try:
        st = path.stat()
        return f'{path}:{st.st_mtime_ns}:{st.st_size}'
    except OSError:
        return f'{path}:none'


def identity(key: str) -> tuple[str, bool]:
    """(what the list depends on, whether it may be saved on disk). Only file
    names, times and sizes, plus OpenCode's provider key variables (hashed by
    the caller, never saved as is)."""
    path = program(key)
    parts = [_stamp(Path(path))]
    files, known = _sign_in_files(key)
    parts += [_stamp(f) for f in files]
    if key == 'opencode':
        # OpenCode also lists the providers whose keys are in its environment.
        from cognitrix.common.shell import child_env

        env = child_env()
        parts += sorted(f'{k}={v}' for k, v in env.items() if k.endswith(('_API_KEY', '_TOKEN')))
    return '\n'.join(parts), known


# ── running the CLI ──────────────────────────────────────────────────────


def _env() -> dict[str, str]:
    from cognitrix.common.shell import child_env

    return child_env()


class _Child:
    """A CLI started for one look-up, in its own process group, with a
    thread reading its stdout lines. ``close`` stops it and anything it
    started, and the reader with it."""

    def __init__(self, argv: list[str], *, stdin: bool):
        from cognitrix.common.shell import _group_kwargs

        self._tmp = tempfile.TemporaryDirectory(prefix='cognitrix-models-')
        self.cwd = self._tmp.name
        self.deadline = time.monotonic() + TIMEOUT
        self.lines: queue.Queue = queue.Queue()
        self.proc = subprocess.Popen(
            argv, cwd=self.cwd, env=_env(), stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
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

    def __init__(self, argv: list[str]):
        self.child = _Child(argv, stdin=True)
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


def _acp(argv: list[str]) -> list[tuple[str, str]]:
    """The models an ACP agent offers on a new session (closed again at once)."""
    rpc = _Rpc(argv)
    try:
        init = rpc.request('initialize', {
            'protocolVersion': 1,
            'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False},
            'clientInfo': {'name': 'cognitrix', 'title': 'Cognitrix', 'version': '1'}})
        opened = rpc.request('session/new', {'cwd': rpc.child.cwd, 'mcpServers': []})
        session = str(opened.get('sessionId') or '')
        caps = (init.get('agentCapabilities') or {}).get('sessionCapabilities') or {}
        if session and caps.get('close') is not None:
            # So the CLI's own session list doesn't fill up with these look-ups.
            try:
                rpc.request('session/close', {'sessionId': session})
            except NotListed:
                pass
    finally:
        rpc.close()
    out: list[tuple[str, str]] = []
    models = opened.get('models') if isinstance(opened.get('models'), dict) else {}
    for m in models.get('availableModels') or []:
        if isinstance(m, dict):
            out.append((str(m.get('modelId') or ''), str(m.get('name') or '')))
    if not out:
        for option in opened.get('configOptions') or []:
            if isinstance(option, dict) and (option.get('id') == 'model' or option.get('category') == 'model'):
                for o in option.get('options') or []:
                    if isinstance(o, dict):
                        out.append((str(o.get('value') or ''), str(o.get('name') or '')))
    return out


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
        raise NotListed(f'{key} has no model list')
    found = [(m.strip(), n) for m, n in found if m and m.strip()]
    if not found:
        raise NotListed(f'{key} listed no models')
    # A CLI's list is all models it runs: no filtering by name.
    return live_models._build(_rows(found), complete=complete, chat_only=False)
