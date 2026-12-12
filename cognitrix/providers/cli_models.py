"""The models each coding agent CLI says it can use, for the model pickers.

Asked from the CLI installed on this computer, with its own sign-in:
- Codex: ``model/list`` in ``codex app-server``.
- OpenCode: ``opencode models``.
- Antigravity: ``agy models``.
- GitHub Copilot CLI: the models its ACP session offers (``copilot --acp``).
- Claude Code has no list command: the Anthropic API's list stands in for
  it when an Anthropic key is saved (Claude Code takes the same names).

Every call raises when the CLI is missing, not signed in or says nothing
usable; the picker then keeps its built-in list (live_models.get).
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
from typing import Any

logger = logging.getLogger(__name__)

TIMEOUT = 30


class NotListed(RuntimeError):
    """The CLI can't say which models it has (missing, signed out, no such command)."""


def program(key: str) -> str:
    from cognitrix.providers import harness

    found = harness.find_program(key)
    if not found:
        raise NotListed(f'{harness.HARNESSES[key].label} is not installed here')
    return found


def source(key: str) -> str:
    """What the list depends on: the CLI's binary (an update can bring models)."""
    if key == 'claude-code':
        from cognitrix.providers import live_models

        return 'anthropic:' + live_models._source('anthropic')
    path = program(key)
    try:
        stat = os.stat(path)
        return f'{path}:{int(stat.st_mtime)}:{stat.st_size}'
    except OSError:
        return path


def _env() -> dict[str, str]:
    from cognitrix.common.shell import child_env

    return child_env()


def _popen(argv: list[str], cwd: str) -> subprocess.Popen:
    from cognitrix.common.shell import _group_kwargs

    return subprocess.Popen(argv, cwd=cwd, env=_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, **_group_kwargs())


def _run(argv: list[str]) -> str:
    from cognitrix.common.shell import _group_kwargs

    with tempfile.TemporaryDirectory(prefix='cognitrix-models-') as cwd:
        done = subprocess.run(argv, cwd=cwd, env=_env(), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=TIMEOUT, **_group_kwargs())
    out = done.stdout.decode('utf-8', 'replace')
    if done.returncode != 0:
        raise NotListed((done.stderr.decode('utf-8', 'replace') or out).strip()[-300:] or f'exit {done.returncode}')
    return out


def _rpc(argv: list[str], requests: list[dict[str, Any]], want: int, *, jsonrpc: bool = True,
         close_session: bool = False) -> dict[str, Any]:
    """Send ``requests`` (newline JSON) and return the reply with id ``want``.
    ``close_session``: close the ACP session that reply opened (so the CLI's
    own session list doesn't fill up with these look-ups)."""
    with tempfile.TemporaryDirectory(prefix='cognitrix-models-') as cwd:
        proc = _popen(argv, cwd)
        lines: queue.Queue = queue.Queue()

        def read() -> None:
            for raw in proc.stdout:  # type: ignore[union-attr]
                lines.put(raw)
            lines.put(None)

        threading.Thread(target=read, daemon=True).start()
        try:
            for message in requests:
                body = {'jsonrpc': '2.0', **message} if jsonrpc else message
                text = json.dumps(body).replace('"__CWD__"', json.dumps(cwd))
                proc.stdin.write((text + '\n').encode('utf-8'))  # type: ignore[union-attr]
                proc.stdin.flush()  # type: ignore[union-attr]
            deadline = time.monotonic() + TIMEOUT
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise NotListed('the CLI did not answer in time')
                try:
                    raw = lines.get(timeout=left)
                except queue.Empty:
                    raise NotListed('the CLI did not answer in time') from None
                if raw is None:
                    raise NotListed('the CLI closed before answering')
                try:
                    reply = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(reply, dict) or reply.get('id') != want:
                    continue
                if reply.get('error'):
                    raise NotListed(str((reply['error'] or {}).get('message') or reply['error'])[:300])
                result = reply.get('result') or {}
                if close_session and result.get('sessionId'):
                    _close(proc, lines, str(result['sessionId']))
                return result
        finally:
            try:
                proc.stdin.close()  # type: ignore[union-attr]
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 - best effort
                proc.kill()


def _close(proc: subprocess.Popen, lines: queue.Queue, session_id: str) -> None:
    try:
        proc.stdin.write((json.dumps({'jsonrpc': '2.0', 'id': 99, 'method': 'session/close',  # type: ignore[union-attr]
                                      'params': {'sessionId': session_id}}) + '\n').encode('utf-8'))
        proc.stdin.flush()  # type: ignore[union-attr]
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            raw = lines.get(timeout=max(0.05, deadline - time.monotonic()))
            if raw is None or b'"id":99' in raw.replace(b' ', b''):
                return
    except (OSError, ValueError, queue.Empty):
        pass


def _rows(found: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """(id, name) in the CLI's own order, first = best: newest-first order for _build."""
    count = len(found)
    return [{'id': model_id, 'name': name, 'created': count - i} for i, (model_id, name) in enumerate(found)]


def _codex() -> list[tuple[str, str]]:
    result = _rpc([program('codex'), 'app-server'], [
        {'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'cognitrix', 'version': '1'}}},
        {'method': 'initialized'},
        {'id': 2, 'method': 'model/list', 'params': {}},
    ], 2)
    return [(str(m.get('model') or m.get('id') or ''), str(m.get('displayName') or ''))
            for m in result.get('data') or [] if isinstance(m, dict) and not m.get('hidden')]


def _acp(key: str, argv: list[str]) -> list[tuple[str, str]]:
    """The models an ACP agent offers on a new session (closed again at once)."""
    result = _rpc(argv, [
        {'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': 1,
            'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False},
            'clientInfo': {'name': 'cognitrix', 'title': 'Cognitrix', 'version': '1'}}},
        {'id': 2, 'method': 'session/new', 'params': {'cwd': '__CWD__', 'mcpServers': []}},
    ], 2, close_session=True)
    out: list[tuple[str, str]] = []
    models = result.get('models') if isinstance(result.get('models'), dict) else {}
    for m in models.get('availableModels') or []:
        if isinstance(m, dict):
            out.append((str(m.get('modelId') or ''), str(m.get('name') or '')))
    if not out:
        for option in result.get('configOptions') or []:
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


def _claude_code() -> list[tuple[str, str]]:
    from cognitrix.providers import live_models

    try:
        found, _live = live_models.get('anthropic')
    except Exception as exc:
        raise NotListed('Claude Code has no model list; no Anthropic key to stand in') from exc
    return [(m, found.names.get(m, '')) for m in found.models if m.startswith('claude-')]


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
        found, complete = _acp(key, [program(key), '--acp', '--stdio', '--no-auto-update']), True
    elif key == 'claude-code':
        # The API's list: the CLI may also take aliases (opus, sonnet) and more.
        found, complete = _claude_code(), False
    else:
        raise NotListed(f'{key} has no model list')
    found = [(m.strip(), n) for m, n in found if m and m.strip()]
    if not found:
        raise NotListed(f'{key} listed no models')
    return live_models._build(_rows(found), complete=complete)
