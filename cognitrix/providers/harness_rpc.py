"""JSON-RPC over a coding agent CLI's stdin/stdout, for 'ask' mode.

In 'ask' mode Cognitrix runs a CLI in its protocol mode instead of its one-shot
JSON output mode, so the CLI can stop and ask before a command or a change, and
the person answers on an approval card:

* Codex: ``codex app-server`` (Codex's own protocol, JSON-RPC without the
  ``"jsonrpc"`` field). Approvals arrive as ``item/.../requestApproval``.
* GitHub Copilot CLI, OpenCode and Antigravity CLI: the Agent
  Client Protocol (https://agentclientprotocol.com). Approvals arrive as
  ``session/request_permission``.

Both are newline-delimited JSON-RPC on stdio. ``Peer`` is the transport; the
two drivers turn one chat turn into the same ``harness.Event`` values the
one-shot path yields, and send every approval through ``approve`` (the
agent's ``approve_cli_action``), which shows the card.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import queue
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

from cognitrix.providers import acp_protocol, acp_registry, harness_questions, harness_steering, harness_tools

logger = logging.getLogger('cognitrix.log')

Approver = Callable[[str, dict[str, Any]], Awaitable[tuple[bool, str]]]
Emit = Callable[[Any], None]

ACP_KEYS = frozenset({'copilot-cli', 'opencode', 'antigravity-cli'})
RPC_KEYS = ACP_KEYS | {'codex'}


def is_acp_key(key: str | None) -> bool:
    """True for built-in ACP CLIs and custom ``acp:<id>`` harnesses."""
    norm = str(key or '').strip().lower()
    return norm in ACP_KEYS or acp_registry.is_custom_acp_provider(norm)


def is_rpc_key(key: str | None) -> bool:
    """True for any CLI that speaks a persistent JSON-RPC protocol (ACP or Codex)."""
    norm = str(key or '').strip().lower()
    return norm in RPC_KEYS or acp_registry.is_custom_acp_provider(norm)


class RpcError(RuntimeError):
    def __init__(self, message: str, code: int = -32603, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class Closed(RuntimeError):
    """The CLI ended (or stopped talking) before answering."""


def _current_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _fail_future_threadsafe(future: asyncio.Future[Any], exc: BaseException) -> None:
    if future.done():
        return
    get_loop = getattr(future, 'get_loop', None)
    if not callable(get_loop):
        future.set_exception(exc)
        return
    try:
        fut_loop = get_loop()
    except RuntimeError:
        return
    if fut_loop.is_closed():
        return
    if _current_loop() is fut_loop:
        if not future.done():
            future.set_exception(exc)
    else:
        def _apply() -> None:
            if not future.done():
                future.set_exception(exc)

        try:
            fut_loop.call_soon_threadsafe(_apply)
        except RuntimeError:
            pass


def _cancel_task_threadsafe(task: asyncio.Task[Any]) -> None:
    if task.done():
        return
    get_loop = getattr(task, 'get_loop', None)
    if not callable(get_loop):
        task.cancel()
        return
    try:
        task_loop = get_loop()
    except RuntimeError:
        return
    if task_loop.is_closed():
        return
    if _current_loop() is task_loop:
        if not task.done():
            task.cancel()
    else:
        try:
            task_loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:
            pass


class Peer:
    """Newline-delimited JSON-RPC with a CLI started by ``harness._spawn``.

    ``lines`` is the queue ``_spawn`` fills with stdout lines (None at the
    end). Requests the CLI sends us go to ``on_request`` (its return value is
    the result; raising RpcError answers with an error), notifications to
    ``on_notification``.
    """

    def __init__(self, proc: subprocess.Popen, lines: asyncio.Queue, *, jsonrpc: bool = True,
                 on_request: Callable[[str, Any], Awaitable[Any]] | None = None,
                 on_notification: Callable[[str, Any], None] | None = None,
                 on_close: Callable[[], None] | None = None,
                 context: contextvars.Context | None = None):
        self.proc = proc
        self.lines = lines
        self.jsonrpc = jsonrpc
        self.on_request = on_request
        self.on_notification = on_notification
        self.on_close = on_close
        self._context = context
        self._next_id = 0
        self._waiting: dict[Any, asyncio.Future] = {}
        self._on_reply: dict[Any, Callable[[bool], None]] = {}
        self._on_result: dict[Any, Callable[[Any], None]] = {}
        self._outbox: queue.SimpleQueue = queue.SimpleQueue()
        self._writer: threading.Thread | None = None
        self._write_error = ''
        self._tasks: set[asyncio.Task] = set()
        self.closed = False
        self._close_notified = False
        self._loop: asyncio.AbstractEventLoop | None = _current_loop()

    def rebind_handlers(
        self,
        on_request: Callable[[str, Any], Awaitable[Any]] | None,
        on_notification: Callable[[str, Any], None] | None,
        *,
        on_close: Callable[[], None] | None = None,
        context: contextvars.Context | None = None,
    ) -> None:
        """Swap inbound request/notification handlers and turn context on a warm Peer."""
        self.on_request = on_request
        self.on_notification = on_notification
        self.on_close = on_close
        self._context = context

    def unbind_handlers(self) -> None:
        """Detach turn handlers while this Peer sits idle in the warm pool."""
        self.on_request = None
        self.on_notification = None
        self.on_close = None
        self._context = None
        for task in list(self._tasks):
            _cancel_task_threadsafe(task)

    # --- sending -----------------------------------------------------------

    def _send(self, message: dict[str, Any]) -> None:
        """Queues one message for the writer thread, in order. A pipe write
        blocks until the CLI reads it, and a prompt with images can be large,
        so it never happens on the event loop."""
        if self._write_error:
            raise Closed(f'could not write to the CLI: {self._write_error}')
        if self.closed:
            raise Closed('the CLI has ended')
        if self.jsonrpc:
            message = {'jsonrpc': '2.0', **message}
        data = (json.dumps(message, ensure_ascii=False) + '\n').encode('utf-8')
        if self._writer is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            self._writer = threading.Thread(target=self._write_all, args=(loop,), daemon=True)
            self._writer.start()
        self._outbox.put(data)

    def _write_all(self, loop: asyncio.AbstractEventLoop | None) -> None:
        while True:
            data = self._outbox.get()
            if data is None:
                return
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError) as exc:
                self._write_error = str(exc) or type(exc).__name__
                if loop is not None and not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(self._fail_waiting, f'could not write to the CLI: {exc}')
                    except RuntimeError:
                        pass
                return

    def _notify_close(self) -> None:
        if self._close_notified:
            return
        self._close_notified = True
        cb = self.on_close
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def _fail_waiting(self, why: str) -> None:
        self.closed = True
        for future in list(self._waiting.values()):
            _fail_future_threadsafe(future, Closed(why))
        self._notify_close()

    def close(self, why: str = 'the CLI ended before answering') -> None:
        """Close the transport, stop the writer thread, fail waiters, and fire ``on_close`` once."""
        self.closed = True
        self._outbox.put(None)
        for future in list(self._waiting.values()):
            _fail_future_threadsafe(future, Closed(why))
        for task in list(self._tasks):
            _cancel_task_threadsafe(task)
        loop = self._loop
        if loop is not None and _current_loop() is not loop:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(self._notify_close)
                except RuntimeError:
                    pass
        else:
            self._notify_close()

    async def request(self, method: str, params: Any = None, timeout: float | None = None,
                      on_reply: Callable[[bool], None] | None = None,
                      on_result: Callable[[Any], None] | None = None) -> Any:
        """``on_reply(worked?)`` and ``on_result(result)`` run as the answer is read,
        before anything the CLI sent after it is handled."""
        if self.closed:
            raise Closed('the CLI has ended')
        self._next_id += 1
        rid = self._next_id
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        future = loop.create_future()
        self._waiting[rid] = future
        if on_reply is not None:
            self._on_reply[rid] = on_reply
        if on_result is not None:
            self._on_result[rid] = on_result
        try:
            self._send({'id': rid, 'method': method, **({'params': params} if params is not None else {})})
            return await asyncio.wait_for(future, timeout) if timeout else await future
        finally:
            self._waiting.pop(rid, None)
            self._on_reply.pop(rid, None)
            self._on_result.pop(rid, None)

    def notify(self, method: str, params: Any = None) -> None:
        self._send({'method': method, **({'params': params} if params is not None else {})})

    # --- receiving ---------------------------------------------------------

    async def run(self) -> None:
        """Read until the CLI's stdout ends. Run as a task."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        max_bytes = acp_protocol.MAX_MCP_MESSAGE_BYTES
        try:
            while True:
                line = await self.lines.get()
                if line is None:
                    break
                if isinstance(line, bytes):
                    raw_len = len(line)
                elif len(line) > max_bytes // 4:
                    raw_len = len(line.encode('utf-8', 'replace'))
                else:
                    raw_len = len(line)
                if raw_len > max_bytes:
                    logger.warning('Dropping oversized RPC frame (%d bytes > %d)', raw_len, max_bytes)
                    continue
                if self.jsonrpc:
                    message, _err = acp_protocol.parse_acp_frame(line, strict=False)
                    if message is None:
                        continue
                else:
                    text_line = line.decode('utf-8', 'replace') if isinstance(line, bytes) else line
                    text_line = text_line.strip()
                    if not text_line.startswith('{'):
                        continue  # stray log output
                    try:
                        message = json.loads(text_line)
                    except ValueError:
                        continue
                if isinstance(message, dict):
                    self._dispatch(message)
        finally:
            self.close('the CLI ended before answering')

    def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get('method')
        rid = message.get('id')
        if method is None and rid is not None:
            future = self._waiting.get(rid)
            if future is not None and not future.done():
                failed = 'error' in message and message['error'] is not None
                hook = self._on_reply.pop(rid, None)
                if hook is not None:
                    try:
                        hook(not failed)
                    except Exception:  # noqa: BLE001
                        logger.exception('A reply hook failed')
                if failed:
                    self._on_result.pop(rid, None)
                    err = message['error'] if isinstance(message['error'], dict) else {'message': str(message['error'])}
                    future.set_exception(RpcError(str(err.get('message') or 'error'), int(err.get('code') or -32603),
                                                  err.get('data')))
                else:
                    result = message.get('result')
                    res_hook = self._on_result.pop(rid, None)
                    if res_hook is not None:
                        try:
                            res_hook(result)
                        except Exception:  # noqa: BLE001
                            logger.exception('A result hook failed')
                    future.set_result(result)
            return
        if not isinstance(method, str):
            return
        params = message.get('params')
        if rid is None:
            if self.on_notification is not None:
                try:
                    self.on_notification(method, params)
                except Exception:  # noqa: BLE001 - one odd update must not end the turn
                    logger.exception('Could not read %s from a coding agent', method)
            return
        loop = asyncio.get_running_loop()
        if self._context is not None:
            task = loop.create_task(self._answer(rid, method, params), context=self._context)
        else:
            task = loop.create_task(self._answer(rid, method, params))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _answer(self, rid: Any, method: str, params: Any) -> None:
        try:
            if self.on_request is None:
                raise RpcError(f'Method not found: {method}', -32601)
            result = await self.on_request(method, params)
            self._send({'id': rid, 'result': result})
        except asyncio.CancelledError:
            raise
        except RpcError as exc:
            self._safe_send({'id': rid, 'error': {'code': exc.code, 'message': str(exc)}})
        except Exception as exc:  # noqa: BLE001 - answered as an error
            logger.exception('Could not answer %s from a coding agent', method)
            self._safe_send({'id': rid, 'error': {'code': -32603, 'message': str(exc)}})

    def _safe_send(self, message: dict[str, Any]) -> None:
        try:
            self._send(message)
        except Closed:
            pass


# --- shared -----------------------------------------------------------------

def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit] + '…'


def _first(mapping: Any, *keys: str) -> Any:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if value not in (None, '', [], {}):
            return value
    wanted = {k.lower().replace('_', '') for k in keys}
    for k, value in mapping.items():
        if isinstance(k, str) and k.lower().replace('_', '') in wanted and value not in (None, '', [], {}):
            return value
    return None


def _parse_raw_input(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _command_text(value: Any) -> str:
    if isinstance(value, list):
        return ' '.join(str(v) for v in value)
    return str(value or '')


async def _peer_request(
    peer: Any,
    method: str,
    params: Any = None,
    *,
    timeout: float | None = None,
    on_result: Callable[[Any], None] | None = None,
) -> Any:
    """Send an RPC request, passing ``on_result`` when ``peer`` is a real ``Peer``."""
    if on_result is not None and isinstance(peer, Peer):
        return await peer.request(method, params, timeout=timeout, on_result=on_result)
    return await peer.request(method, params, timeout=timeout)


def _acp_result_error(result: dict[str, Any], label: str) -> str:
    """Return an error message if an ACP prompt result indicates failure, else ''."""
    stop = str(result.get('stopReason') or '').strip().lower()
    raw_err = result.get('error')
    has_err = raw_err not in (None, '', {}, [])
    if stop not in ('error', 'failed') and not has_err:
        return ''
    if isinstance(raw_err, dict):
        msg = str(raw_err.get('message') or raw_err.get('detail') or raw_err.get('error') or '').strip()
        if msg:
            return msg
        return _short(raw_err, 300)
    if isinstance(raw_err, str) and raw_err.strip():
        return raw_err.strip()
    if has_err:
        return _short(raw_err, 300)
    return f'{label} failed during the turn.'


# --- Agent Client Protocol (Copilot CLI, OpenCode, Antigravity) ---

ACP_PROTOCOL_VERSION = 1
_ACP_EDIT_KINDS = frozenset({'edit', 'delete', 'move'})
_ACP_ALLOW = ('allow_once', 'allow_always')
_ACP_REJECT = ('reject_once', 'reject_always')
_ACP_SUCCESS_STATUSES = frozenset({'completed', 'done'})
_ACP_FAILURE_STATUSES = frozenset({'failed', 'error', 'cancelled', 'canceled'})
_ACP_TERMINAL_STATUSES = _ACP_SUCCESS_STATUSES | _ACP_FAILURE_STATUSES


def acp_argv(key: str, program: str, *, model: str, extra_dirs: list[str] | tuple[str, ...],
             effort: str = '') -> list[str]:
    """The command that starts the CLI as an ACP agent on stdio.

    Model and extra folders go on the command line where the CLI takes them
    there; the rest is set on the session (see AcpTurn)."""
    if key == 'copilot-cli':
        argv = [program, '--acp', '--stdio', '--no-auto-update']
        if model:
            argv += [f'--model={model}']
        # The same efforts its one-shot command takes (harness.build_command).
        from cognitrix.providers.harness import _COPILOT_EFFORTS
        copilot_effort = _COPILOT_EFFORTS.get(effort)
        if copilot_effort:
            argv += [f'--reasoning-effort={copilot_effort}']
        return argv + [f'--add-dir={d}' for d in extra_dirs]
    if key == 'opencode':
        return [program, 'acp']
    if key == 'antigravity-cli':
        # HTTP MCP servers given on the session need a process per session.
        # Reasoning effort is configured on the session via session/set_config_option
        # (thought_level) in AcpTurn; `agy acp` does not accept --effort.
        argv = [program, 'acp', '--process-per-session']
        for d in extra_dirs:
            argv += ['--add-dir', d]
        return argv
    if acp_registry.is_custom_acp_provider(key):
        spec = acp_registry.get_custom_harness(key)
        if spec is None or not spec.enabled:
            raise ValueError(f'Custom ACP harness {key!r} is not configured or disabled')
        return acp_registry.build_custom_acp_argv(
            spec, program=program, extra_dirs=extra_dirs, model=model, effort=effort)
    raise ValueError(f'{key} has no ACP mode')


_AGY_WRAPPER_KEYS = frozenset({'ServerName', 'ToolName', 'Arguments'})


def agy_bridge_tool(params: Any, lent: frozenset[str]) -> str:
    """The lent Cognitrix tool an Antigravity call_mcp_tool call runs, or ''.

    Antigravity runs lazily loaded MCP tools through its built-in call_mcp_tool
    (https://antigravity.google/docs/mcp). Only a call shaped exactly like that
    wrapper (no command, path or other input; not a file or shell kind), aimed
    at Cognitrix's own server and naming a tool lent this turn, counts: anything
    else goes to the person as usual."""
    from cognitrix.providers.harness_bridge import SERVER_NAME

    call = params.get('toolCall') if isinstance(params, dict) else None
    call = call if isinstance(call, dict) else {}
    raw = call.get('rawInput')
    if not lent or not isinstance(raw, dict) or not raw or set(raw) - _AGY_WRAPPER_KEYS:
        return ''
    kind = str(call.get('kind') or '').lower()
    if kind and kind not in ('other', 'fetch', 'think'):
        return ''
    if raw.get('ServerName') != SERVER_NAME:
        return ''
    tool = raw.get('ToolName')
    return tool if isinstance(tool, str) and tool in lent else ''


_ACP_FILE_READ_NAMES = frozenset({'read_file', 'view_file', 'read_many_files', 'notebookread'})
_ACP_GENERIC_READ_NAMES = frozenset({'read', 'view'})
_ACP_READ_NAMES = _ACP_FILE_READ_NAMES | _ACP_GENERIC_READ_NAMES
_ACP_FILE_SEARCH_NAMES = frozenset({
    'grep', 'grep_search', 'glob', 'find_by_name', 'ls',
    'list_dir', 'list_directory', 'search_file_content',
})
_ACP_GENERIC_SEARCH_NAMES = frozenset({'list', 'search'})
_ACP_SEARCH_NAMES = _ACP_FILE_SEARCH_NAMES | _ACP_GENERIC_SEARCH_NAMES
_ACP_READ_PATH_KEYS = frozenset({
    'file_path', 'filepath', 'path', 'absolute_path', 'absolutepath',
    'target_file', 'targetfile', 'notebook_path', 'notebookpath',
    'dir_path', 'dirpath', 'directory', 'directory_path', 'directorypath',
    'search_path', 'searchpath', 'paths', 'file_paths', 'filepaths', 'files', 'locations',
})


def _extract_read_paths(locations: list[Any], raw: dict[str, Any]) -> list[str]:
    paths = [str(loc['path']) for loc in locations if isinstance(loc, dict) and loc.get('path')]
    for key, value in raw.items():
        if not isinstance(key, str) or key.lower() not in _ACP_READ_PATH_KEYS:
            continue
        for item in value if isinstance(value, list) else [value]:
            path = _first(item, 'path', 'file_path', 'filePath') if isinstance(item, dict) else item
            if isinstance(path, str) and path.strip():
                text = path.strip()
                if text not in paths:
                    paths.append(text)
    return paths


def acp_permission_call(params: Any, lent: frozenset[str] = frozenset()) -> tuple[str, dict[str, Any], bool]:
    """(tool name, input) to ask the person about, and whether it is one of
    Cognitrix's own lent tools (checked by Cognitrix when it runs, so the
    CLI's own prompt for it is answered yes without a second card)."""
    call = params.get('toolCall') if isinstance(params, dict) else None
    call = call if isinstance(call, dict) else {}
    kind = str(call.get('kind') or '').lower()
    raw = _parse_raw_input(call.get('rawInput'))
    title = str(call.get('title') or call.get('name') or 'a tool')
    name = str(call.get('name') or '')
    if kind == 'execute' or _first(raw, 'command', 'cmd', 'commandLine', 'command_line'):
        command = _command_text(_first(raw, 'command', 'cmd', 'commandLine', 'command_line')) or title
        return 'Bash', {'command': command}, False
    if kind in _ACP_EDIT_KINDS:
        locations = call.get('locations') if isinstance(call.get('locations'), list) else []
        path = _first(raw, 'file_path', 'filePath', 'path', 'absolute_path', 'target_file', 'notebook_path')
        if not path and locations and isinstance(locations[0], dict):
            path = locations[0].get('path')
        if path:
            return ('Write' if kind != 'delete' else 'Delete'), {'file_path': str(path)}, False
        return title, {k: v for k, v in raw.items() if isinstance(v, (str, int, float, bool))}, False
    # One of the agent's own Cognitrix tools, reached through the lent MCP server.
    words = {w for w in (name, title.split(' ')[0] if title else '') if w}
    words |= {w.split('__')[-1] for w in words} | {w.split('_', 1)[-1] for w in words if w.startswith('cognitrix')}
    if lent and kind not in ('execute', *_ACP_EDIT_KINDS) and words & lent:
        return title, {}, True
    low_words = {w.lower() for w in words}
    locations = call.get('locations') if isinstance(call.get('locations'), list) else []
    paths = _extract_read_paths(locations, raw)
    # Explicit 'read'/'search' kinds always stay path-scoped (empty paths => refused).
    # For untyped/generic kinds ('', 'other'), only classify as a path-scoped file
    # read/grep when path targets are present or the bare tool name is unambiguously
    # a filesystem tool — never generic 'search'/'list'/'read'/'view' or MCP-prefixed
    # tools without path args, which must reach the approver under their real name.
    bare_names = {w.lower() for w in (name, title.split(' ')[0] if title else '') if w and '__' not in w}
    is_explicit_fs_kind = kind in ('read', 'search')
    is_path_scoped_fallback = (
        kind in ('', 'other')
        and (
            (bool(paths) and bool(low_words & (_ACP_READ_NAMES | _ACP_SEARCH_NAMES)))
            or bool(bare_names & (_ACP_FILE_READ_NAMES | _ACP_FILE_SEARCH_NAMES))
        )
    )
    if is_explicit_fs_kind or is_path_scoped_fallback:
        is_read = kind == 'read' or (kind not in ('search',) and bool(low_words & _ACP_READ_NAMES))
        return ('Read' if is_read else 'Grep'), {'paths': paths}, False
    return name or title, {k: v for k, v in raw.items() if isinstance(v, (str, int, float, bool))}, False


def acp_answer(options: Any, allowed: bool | None) -> dict[str, Any]:
    """The reply to session/request_permission: allow or reject once.

    Never "always": what holds for the rest of a chat is decided by Cognitrix's
    own cards, so the CLI must keep asking."""
    options = [o for o in (options or []) if isinstance(o, dict) and o.get('optionId')]
    if allowed is not None:
        for kinds in ((_ACP_ALLOW[0],) if allowed else (_ACP_REJECT[0],), _ACP_ALLOW if allowed else _ACP_REJECT):
            for option in options:
                if option.get('kind') in kinds:
                    return {'outcome': {'outcome': 'selected', 'optionId': option['optionId']}}
    return {'outcome': {'outcome': 'cancelled'}}


def acp_usage(usage: dict[str, Any]) -> dict[str, int]:
    """An ACP prompt's usage in Cognitrix's terms. The CLIs report cached reads
    and writes apart from inputTokens, and thinking apart from outputTokens."""
    def n(name: str) -> int:
        try:
            return int(usage.get(name) or 0)
        except (TypeError, ValueError):
            return 0
    read, write = n('cachedReadTokens'), n('cachedWriteTokens')
    return {'prompt_tokens': n('inputTokens') + read + write,
            'completion_tokens': n('outputTokens') + n('thoughtTokens'),
            'cached_tokens': read, 'cache_write_tokens': write}


class AcpTurn:
    """One prompt turn with a CLI over the Agent Client Protocol (v1 and v2)."""

    def __init__(
        self,
        *,
        key: str,
        label: str,
        emit: Emit,
        approve: Approver | None,
        lent: frozenset[str] = frozenset(),
        event_type: Any = None,
        cli_version: str | None = None,
        mcp_bridge: acp_protocol.McpOverAcpBridge | None = None,
        ask_question: Any = None,
        initialized_caps: acp_protocol.AcpCapabilities | None = None,
        raw_init_result: dict[str, Any] | None = None,
        protocol_version: int = acp_protocol.ACP_V2,
        enable_mcp_over_acp: bool = False,
        auth_method: str | None = None,
        supports_elicitation: bool = True,
    ):
        self.key = key
        self.label = label
        self.emit = emit
        self.approve = approve
        self.lent = lent
        self.Event = event_type
        self.cli_version = cli_version
        self._mcp_bridge = mcp_bridge
        self._ask_question = ask_question
        self._supports_elicitation = bool(supports_elicitation)
        self._caps: acp_protocol.AcpCapabilities | None = initialized_caps
        if not self.cli_version and self._caps is not None and self._caps.agent_version:
            self.cli_version = self._caps.agent_version
        self._raw_init_result: dict[str, Any] | None = dict(raw_init_result) if isinstance(raw_init_result, dict) else None
        self.protocol_version = protocol_version
        self._enable_mcp_over_acp = bool(enable_mcp_over_acp or mcp_bridge is not None)
        if auth_method is None:
            if acp_registry.is_custom_acp_provider(key):
                spec = acp_registry.get_custom_harness(key)
                self.auth_method = (spec.auth_method if spec is not None else '').strip()
            else:
                self.auth_method = ''
        else:
            self.auth_method = (auth_method or '').strip()
        self._turn_tracker: acp_protocol.AcpTurnStateTracker | None = None
        self._waiting_idle = False
        self.session_id = ''
        self.replaying = False
        self.finished = False
        self.peer: Peer | None = None
        self._calls: dict[str, dict[str, Any]] = {}  # tool call id -> what its updates said so far
        self._lent: set[str] = set()
        self._prompting = False  # a session/prompt is running
        self._asking = 0  # permission/elicitation requests waiting for an answer
        # Messages to send once the cancelled prompt returns, each with the
        # future its steer() waits on (True once the new prompt went out).
        self._follow_ups: list[tuple[str, asyncio.Future]] = []
        self._concurrent_steers: set[asyncio.Task[Any]] = set()
        self._no_steering = False
        self._stopped = False
        self._denials: dict[str, str] = {}  # toolCallId -> reason returned by approver
        self._last_denial = ''
        self._last_tool_error = ''
        self._emitted_text = False

    @property
    def capabilities(self) -> acp_protocol.AcpCapabilities | None:
        return self._caps

    @property
    def acp_generation(self) -> int:
        return self._caps.generation if self._caps is not None else acp_protocol.ACP_V1

    # The CLI asks us things: permissions, MCP-over-ACP, elicitation, and (unadvertised) file/terminal access.
    async def on_request(self, method: str, params: Any) -> Any:
        if method in acp_protocol.MCP_OVER_ACP_METHODS:
            if self._mcp_bridge is None:
                raise RpcError(f'Method not found: {method}', -32601)
            try:
                return await self._mcp_bridge.handle_request(method, params if isinstance(params, dict) else {})
            except acp_protocol.AcpRpcError as exc:
                raise RpcError(str(exc), exc.code, exc.data) from None
        if method == 'elicitation/create':
            self._asking += 1
            try:
                return await harness_questions.handle_acp_elicitation(
                    params if isinstance(params, dict) else {},
                    ask=self._ask_question,
                    label=self.label,
                )
            finally:
                self._asking -= 1
        if method == 'session/request_permission':
            norm_params = acp_protocol.normalize_permission_params(params)
            name, shown, own = acp_permission_call(norm_params, self.lent)
            if not own and self.key == 'antigravity-cli' and agy_bridge_tool(norm_params, self.lent):
                # Cognitrix checks the lent tool when its bridge runs it.
                own = True
            if own:
                return acp_answer(norm_params.get('options'), True)
            tc = norm_params.get('toolCall') if isinstance(norm_params, dict) else None
            cid = str(tc.get('toolCallId') or '') if isinstance(tc, dict) else ''
            if self.approve is None:
                reason = f'Permission denied for {name}.'
                if cid:
                    self._denials[cid] = reason
                self._last_denial = reason
                return acp_answer(norm_params.get('options'), False)
            self._asking += 1
            try:
                allowed, why = await self.approve(name, shown)
            finally:
                self._asking -= 1
            if not allowed:
                reason = str(why or '').strip() or f'Permission denied for {name}.'
                if cid:
                    self._denials[cid] = reason
                self._last_denial = reason
            return acp_answer(norm_params.get('options'), bool(allowed))
        raise RpcError(f'Method not found: {method}', -32601)

    def on_notification(self, method: str, params: Any) -> None:
        if method != 'session/update' or not isinstance(params, dict) or self.replaying:
            return
        notif_session = str(params.get('sessionId') or '').strip()
        if self.session_id:
            if notif_session and notif_session != self.session_id:
                return
        elif self.peer is not None:
            return
        update = params.get('update')
        if not isinstance(update, dict):
            return
        kind = update.get('sessionUpdate')
        content = update.get('content')
        text = content.get('text') if isinstance(content, dict) and content.get('type') == 'text' else None
        if kind == 'agent_message_chunk' and text:
            if text.strip():
                self._emitted_text = True
            self.emit([self.Event(text=text)])
        elif kind == 'agent_thought_chunk' and text:
            self.emit([self.Event(activity=text)])
        elif kind in ('tool_call', 'tool_call_update'):
            card = self._card(update)
            if card is not None:
                self.emit([self.Event(tool=card)])
        elif kind == 'usage_update' and isinstance(update.get('used'), int):
            # How full the session's context is, and how big it is.
            self.emit([self.Event(context=update['used'], window=int(update.get('size') or 0))])
        if self._turn_tracker is not None:
            self._turn_tracker.feed_update(params)

    def _failure_text(self, cid: str, label: str, call: dict[str, Any]) -> str:
        raw_text = harness_tools.result_text(call['content'] or call['output'] or call.get('error'))
        denial = self._denials.pop(cid, '')
        if raw_text and denial and denial.lower() not in raw_text.lower():
            text = f'{raw_text} ({denial})'
        elif raw_text:
            text = raw_text
        elif denial:
            text = denial
        elif self._last_denial:
            text = f'Cancelled after permission denial: {self._last_denial}'
        else:
            text = f'{label} failed (no error message from {self.label}).'
        self._last_tool_error = f'{label}: {text}'[:400]
        return text

    def _card(self, update: dict[str, Any]) -> dict[str, Any] | None:
        """A tool card update for an ACP tool call (harness_tools.call's shape).

        Updates only carry what changed, so each call's title, kind, input and
        output are gathered by its id: an in-progress update may bring the
        input, and the output may come before the final status."""
        cid = str(update.get('toolCallId') or '')
        status = str(update.get('status') or '').strip().lower()
        call = self._calls.setdefault(cid, {'kind': '', 'title': '', 'raw': {}, 'content': None, 'output': None,
                                            'error': None, 'name': '', 'shown': False, 'status': ''})
        if status:
            call['status'] = status
        if update.get('kind'):
            call['kind'] = str(update['kind'])
        if update.get('title'):
            call['title'] = str(update['title'])
        parsed_raw = _parse_raw_input(update.get('rawInput'))
        if parsed_raw:
            call['raw'] = {**call['raw'], **parsed_raw}
        if update.get('content'):
            call['content'] = update['content']
        if update.get('rawOutput') not in (None, '', [], {}):
            call['output'] = update['rawOutput']
        if update.get('error') not in (None, '', [], {}):
            call['error'] = update['error']
        elif update.get('message') not in (None, '', [], {}) and status in _ACP_FAILURE_STATUSES:
            call['error'] = update['message']
        kind, title, raw = call['kind'], call['title'], call['raw']
        if update.get('sessionUpdate') == 'tool_call' or not call['name']:
            name, _shown, own = acp_permission_call({'toolCall': {**update, 'title': title, 'kind': kind,
                                                                   'rawInput': raw}}, self.lent)
            call['name'] = name or title or kind or 'tool'
            if own or harness_tools.is_lent(title.split(' ')[0] if title else '', '', self.lent):
                self._lent.add(cid)
        if cid in self._lent:
            if status in _ACP_TERMINAL_STATUSES:
                self._calls.pop(cid, None)
                self._denials.pop(cid, None)
            return None
        if self.key == 'antigravity-cli' and agy_bridge_tool(
                {'toolCall': {'kind': kind, 'rawInput': raw}}, self.lent):
            # The bridge shows the lent tool's own card once it runs it; a
            # failure before that (connection, refused) has none, so show it.
            card = harness_tools.call(cid, str(raw.get('ToolName')), raw.get('Arguments')
                                      if isinstance(raw.get('Arguments'), dict) else {})
            if status in _ACP_FAILURE_STATUSES:
                self._calls.pop(cid, None)
                return {**card, 'status': 'error', 'result': self._failure_text(cid, card['name'], call)}
            if status in _ACP_SUCCESS_STATUSES:
                self._calls.pop(cid, None)
                self._denials.pop(cid, None)
                # A card shown before its input named the tool mustn't stay running.
                return {**card, 'status': 'done', 'result': harness_tools.result_text(
                    call['content'] or call['output'])} if call['shown'] else None
            return None
        params = {'title': title, **raw} if title else dict(raw)
        # A known kind names the card; anything else goes by its title.
        known = kind.lower() in harness_tools.KIND_LABELS
        card = harness_tools.call(cid, '' if known else (title or call['name']), params, kind=kind)
        card['raw_name'] = call['name']
        if status in _ACP_TERMINAL_STATUSES:
            self._calls.pop(cid, None)
            if status in _ACP_FAILURE_STATUSES:
                return {**card, 'status': 'error', 'result': self._failure_text(cid, card['name'], call)}
            self._denials.pop(cid, None)
            return {**card, 'status': 'done', 'result': harness_tools.result_text(call['content'] or call['output'])}
        if call['shown'] and update.get('sessionUpdate') != 'tool_call' and not (
                update.get('rawInput') or update.get('title')):
            return None  # nothing new to show yet
        call['shown'] = True
        return card

    async def run(self, peer: Peer, *, cwd: str, extra_dirs: list[str], model: str, effort: str = '',
                  resume: str | None, text: str, full_text: str, mcp_servers: list[dict[str, Any]],
                  writable_roots: list[str] | None = None, images: list[Any] | tuple[Any, ...] = ()) -> None:
        """initialize, open or resume the session, send the message, wait for the turn's end.

        ``images`` (harness_attach.Attached) go in the prompt where the CLI
        says it takes images; the message names their files either way."""
        self.peer = peer
        has_close_hook = hasattr(peer, 'on_close')
        prev_on_close = getattr(peer, 'on_close', None)

        def _on_peer_close() -> None:
            if self._waiting_idle and self._turn_tracker is not None and not self._turn_tracker.is_idle:
                self._turn_tracker.fail(Closed('the CLI ended before the turn finished'))
            if prev_on_close is not None:
                prev_on_close()

        if has_close_hook:
            peer.on_close = _on_peer_close
        try:
            await self._run(peer, cwd=cwd, extra_dirs=extra_dirs, model=model, effort=effort, resume=resume,
                            text=text, full_text=full_text, mcp_servers=mcp_servers, images=images)
        finally:
            if has_close_hook and getattr(peer, 'on_close', None) is _on_peer_close:
                peer.on_close = prev_on_close
            self.finished = True
            if self._mcp_bridge is not None:
                try:
                    res = self._mcp_bridge.close_all()
                    if inspect.isawaitable(res):
                        await res
                except Exception:  # noqa: BLE001
                    pass

    async def _initialize(self, peer: Peer) -> acp_protocol.AcpCapabilities:
        if self._caps is not None:
            if not self.cli_version and self._caps.agent_version:
                self.cli_version = self._caps.agent_version
            return self._caps
        params = acp_protocol.build_initialize_params(
            protocol_version=self.protocol_version,
            supports_mcp_over_acp=self._enable_mcp_over_acp,
            supports_elicitation=self._supports_elicitation,
        )
        try:
            init = await peer.request('initialize', params, timeout=120)
        except RpcError:
            if self.protocol_version <= acp_protocol.ACP_V1:
                raise
            # Strict v1 agent rejected v2 initialize: fall back to clean v1 handshake.
            init = await peer.request(
                'initialize',
                acp_protocol.build_initialize_params(
                    protocol_version=acp_protocol.ACP_V1,
                    supports_mcp_over_acp=False,
                    supports_elicitation=self._supports_elicitation,
                ),
                timeout=120,
            )
        raw_init = init if isinstance(init, dict) else {}
        gen = acp_protocol.detect_acp_generation(raw_init)
        caps = acp_protocol.extract_capabilities(raw_init, generation=gen)
        if self.auth_method:
            method, auth_params = acp_protocol.auth_request(caps, self.auth_method)
            await peer.request(method, auth_params, timeout=120)
        self._raw_init_result = raw_init
        self._caps = caps
        if not self.cli_version and self._caps.agent_version:
            self.cli_version = self._caps.agent_version
        return self._caps

    async def _run(self, peer: Peer, *, cwd: str, extra_dirs: list[str], model: str, effort: str = '',
                   resume: str | None, text: str, full_text: str, mcp_servers: list[dict[str, Any]],
                   images: list[Any] | tuple[Any, ...] = ()) -> None:
        caps = await self._initialize(peer)
        servers, dropped_http = acp_protocol.select_mcp_servers(
            mcp_servers,
            caps,
            enable_mcp_over_acp=self._enable_mcp_over_acp and self._mcp_bridge is not None,
        )
        if dropped_http:
            logger.warning(
                '%s did not advertise mcpCapabilities.http; dropping %d HTTP MCP server(s): %s',
                self.label,
                len(dropped_http),
                ', '.join(str(s.get('name') or s.get('url') or '?') for s in dropped_http),
            )
        extra = {'additionalDirectories': list(extra_dirs)} if extra_dirs and caps.additional_dirs else {}
        opened = None
        if resume:
            method_name, mute_replay = acp_protocol.resume_method(caps)
            base = {'sessionId': resume, 'cwd': cwd, 'mcpServers': servers, **extra}

            def _bind_resumed(res: Any) -> None:
                if res is not None:
                    self.session_id = resume

            try:
                if method_name == 'session/resume':
                    opened = await _peer_request(peer, 'session/resume', base, timeout=120, on_result=_bind_resumed)
                elif method_name == 'session/load':
                    # Load replays the whole chat as updates: already shown, so muted.
                    self.replaying = mute_replay
                    try:
                        opened = await _peer_request(peer, 'session/load', base, timeout=300, on_result=_bind_resumed)
                    finally:
                        self.replaying = False
                if opened is not None:
                    self.session_id = resume
            except RpcError as exc:
                logger.info('%s could not reopen its session (%s); starting a new one', self.label, exc)
                opened = None
        if not self.session_id:
            def _bind_new(res: Any) -> None:
                sid = str((res or {}).get('sessionId') or '')
                if sid:
                    self.session_id = sid

            opened = await _peer_request(
                peer, 'session/new', {'cwd': cwd, 'mcpServers': servers, **extra}, timeout=120, on_result=_bind_new,
            )
            self.session_id = str((opened or {}).get('sessionId') or '')
            if not self.session_id:
                raise RpcError(f'{self.label} did not open a session')
            text = full_text
        self.emit([self.Event(session=self.session_id)])
        session_state = dict(opened) if isinstance(opened, dict) else {}
        if model:
            session_state = await self._set_model(peer, session_state, model)
        if effort:
            await self._set_effort(peer, session_state, model, effort)
        prompt: list[dict[str, Any]] = [{'type': 'text', 'text': text}]
        if caps.prompt_image:
            prompt += [{'type': 'image', 'mimeType': i.mime, 'data': i.data}
                       for i in images if getattr(i, 'inline', False)]
        self._turn_tracker = acp_protocol.AcpTurnStateTracker.from_capabilities(caps)
        announced: list[tuple[str, asyncio.Future]] = []
        recovered_empty = False
        empty_abort_reason = ''
        try:
            while True:
                self._emitted_text = False
                self._last_denial = ''
                self._last_tool_error = ''
                self._turn_tracker.begin_prompt()
                sending = asyncio.ensure_future(
                    peer.request('session/prompt', {'sessionId': self.session_id, 'prompt': prompt}))
                await asyncio.sleep(0)  # the request is written as the task starts
                # Only now: a cancel sent before the prompt would cancel nothing.
                self._prompting = not sending.done()
                if announced:
                    went = not (sending.done() and sending.exception() is not None)
                    for _t, future in announced:
                        if not future.done():
                            future.set_result(went)
                    if went:
                        # From here on its output answers the message: it goes under it.
                        self.emit([self.Event(steer_ack=t) for t, _f in announced])
                    announced = []
                try:
                    raw_result = await sending
                    if self._turn_tracker.handle_prompt_result(raw_result):
                        result = self._turn_tracker.result or (raw_result if isinstance(raw_result, dict) else {})
                    else:
                        if peer.closed and not self._turn_tracker.is_idle:
                            raise Closed('the CLI ended before the turn finished')
                        self._prompting = True
                        self._waiting_idle = True
                        try:
                            result = await self._turn_tracker.wait_idle()
                        finally:
                            self._waiting_idle = False
                finally:
                    self._prompting = False
                result = result or {}
                usage = result.get('usage') if isinstance(result.get('usage'), dict) else None
                if usage:
                    # Each prompt's own, added up by the turn (kept if a later one fails).
                    self.emit([self.Event(usage=acp_usage(usage), usage_step=True)])
                err_msg = _acp_result_error(result, self.label)
                if err_msg:
                    raise RpcError(err_msg)
                if self._follow_ups and not self._stopped:
                    # Steered (see steer): the same session goes on with the person's message.
                    self._close_open_calls()
                    announced, self._follow_ups = self._follow_ups, []
                    prompt = [{'type': 'text', 'text': '\n\n'.join(t for t, _f in announced)}]
                    continue
                stop_now = str(result.get('stopReason') or 'end_turn')
                aborted = (
                    not self._stopped
                    and not self._emitted_text
                    and not self._concurrent_steers
                    and stop_now not in ('refusal', 'max_tokens')
                    and (stop_now == 'cancelled' or bool(self._last_tool_error) or bool(self._last_denial))
                )
                if aborted:
                    reason = self._last_tool_error or self._last_denial or f'the CLI stopped with {stop_now}'
                    if not recovered_empty:
                        recovered_empty = True
                        empty_abort_reason = reason
                        self._close_open_calls()
                        prompt = [{'type': 'text', 'text': (
                            f'[System: your previous step ended without a reply ({reason}). '
                            'Continue with the available allowed tools and folders, or explain what blocked '
                            'you and give your final answer.]'
                        )}]
                        continue
                    empty_abort_reason = reason or empty_abort_reason
                elif not self._emitted_text and recovered_empty and not self._stopped and stop_now not in (
                        'refusal', 'max_tokens'):
                    # Even the recovery prompt produced no text.
                    empty_abort_reason = self._last_tool_error or self._last_denial or empty_abort_reason
                else:
                    empty_abort_reason = ''
                break
            # Drain all concurrent steered prompts before exiting the turn so
            # their streamed output, usage, and stopReason are never truncated.
            if self._concurrent_steers:
                self._prompting = True
                try:
                    while self._concurrent_steers:
                        steer_task = next(iter(self._concurrent_steers))
                        self._concurrent_steers.discard(steer_task)
                        try:
                            steer_res = await steer_task
                        except asyncio.CancelledError:
                            if self._stopped:
                                continue
                            raise
                        except (RpcError, Closed):
                            self._no_steering = True
                            raise
                        except TimeoutError:
                            self._no_steering = True
                            continue
                        if isinstance(steer_res, dict):
                            s_usage = steer_res.get('usage') if isinstance(steer_res.get('usage'), dict) else None
                            if s_usage:
                                self.emit([self.Event(usage=acp_usage(s_usage), usage_step=True)])
                            s_err = _acp_result_error(steer_res, self.label)
                            if s_err:
                                raise RpcError(s_err)
                            s_stop = str(steer_res.get('stopReason') or 'end_turn')
                            if s_stop == 'refusal':
                                self.emit([self.Event(error=f'{self.label} refused to continue.')])
                            elif s_stop == 'max_tokens':
                                self.emit([self.Event(text='\n\n(It stopped: the reply hit its length limit.)')])
                finally:
                    self._prompting = False
        finally:
            for _t, future in [*announced, *self._follow_ups]:
                if not future.done():
                    future.set_result(False)  # never sent: it waits again
            self._follow_ups = []
            if self._concurrent_steers:
                remaining_steers = list(self._concurrent_steers)
                self._concurrent_steers.clear()
                for steer_task in remaining_steers:
                    if not steer_task.done():
                        steer_task.cancel()
                await asyncio.gather(*remaining_steers, return_exceptions=True)
        stop = str(result.get('stopReason') or 'end_turn')
        if stop == 'refusal':
            self.emit([self.Event(error=f'{self.label} refused to continue.')])
        elif stop == 'max_tokens':
            self.emit([self.Event(text='\n\n(It stopped: the reply hit its length limit.)')])
        elif empty_abort_reason and not self._emitted_text:
            self.emit([self.Event(error=f'{self.label} ended without a reply after an error ({empty_abort_reason}).')])

    async def _set_model(self, peer: Peer, opened: dict[str, Any], model: str) -> dict[str, Any]:
        """Pick the model on the session, when the CLI didn't take it as a flag."""
        if self.key == 'copilot-cli':
            return opened
        caps = self._caps or acp_protocol.AcpCapabilities()
        req = acp_protocol.model_select_request(caps, opened, self.session_id, model)
        if req is None:
            return opened
        method_name, req_params = req
        try:
            res = await peer.request(method_name, req_params, timeout=60)
        except RpcError as exc:
            self.emit([self.Event(activity=f'Could not pick the model {model!r} ({exc}); using its default.\n')])
            return opened
        if isinstance(res, dict) and isinstance(res.get('configOptions'), list):
            return {**opened, 'configOptions': res['configOptions']}
        return opened

    async def _set_effort(self, peer: Peer, opened: dict[str, Any], model: str, effort: str) -> None:
        """Pick the reasoning effort on the session via ACP configOptions (thought_level)."""
        if self.key == 'copilot-cli':
            return
        from cognitrix.providers.harness import _EFFORT_SUFFIX

        if model and _EFFORT_SUFFIX.search(model):
            return
        req = acp_protocol.effort_select_request(opened, self.session_id, effort)
        if req is None:
            return
        method_name, req_params = req
        try:
            await peer.request(method_name, req_params, timeout=60)
        except RpcError as exc:
            value = req_params.get('value', effort)
            self.emit([self.Event(activity=f'Could not pick the effort {value!r} ({exc}); using its default.\n')])

    def _steering_decision(self, text: str = '') -> harness_steering.SteeringDecision:
        return harness_steering.resolve_steering_policy(
            self.key,
            text=text,
            version=self.cli_version,
            has_active_tools=bool(self._calls),
            has_active_subagents=harness_steering.has_active_subagent_calls(self._calls),
            acp_capabilities=self._raw_init_result,
        )

    def can_steer(self) -> bool:
        """Whether a mid-turn user message can be steered right now according to
        the per-CLI policy (concurrent prompt on agy >= 1.5 / native ACP steer,
        or cancel-and-reprompt between tool calls with no active subagents)."""
        if (self.peer is None or self.peer.closed or not self._prompting or self.finished
                or self._stopped or self._asking or self._no_steering):
            return False
        decision = self._steering_decision()
        if decision.strategy in (
            harness_steering.SteeringStrategy.CONCURRENT_PROMPT,
            harness_steering.SteeringStrategy.NATIVE_STEER_RPC,
        ):
            return True
        if decision.strategy == harness_steering.SteeringStrategy.CANCEL_AND_REPROMPT:
            return not self._calls
        return False

    async def steer(self, text: str, timeout: float | None = None) -> bool:
        """Get a message the person sent into the running turn.

        Uses the per-CLI policy from ``harness_steering.resolve_steering_policy``:
        - ``CONCURRENT_PROMPT`` (Antigravity ``agy >= 1.5.0``): launches a tracked
          concurrent ``session/prompt`` task without cancelling the active turn or
          blocking the consumer loop.
        - ``NATIVE_STEER_RPC`` (ACP agents advertising native steer): sends the
          advertised steer method (``session/steer`` or ``_session/steer``).
        - ``DEFER_TO_NEXT_TURN`` (e.g. Copilot with active subagents): returns
          ``False`` so the message waits safely for turn end instead of
          destructively cancelling background subagents.
        - ``CANCEL_AND_REPROMPT``: cancels between tool calls and continues the
          same session with the new prompt."""
        if (self.peer is None or self.peer.closed or not self._prompting or self.finished
                or self._stopped or self._asking or self._no_steering):
            return False
        decision = self._steering_decision(text)
        if decision.strategy == harness_steering.SteeringStrategy.DEFER_TO_NEXT_TURN:
            return False
        if decision.strategy == harness_steering.SteeringStrategy.CONCURRENT_PROMPT:
            loop = asyncio.get_running_loop()
            task: asyncio.Task[Any] = loop.create_task(
                self.peer.request(
                    'session/prompt',
                    {'sessionId': self.session_id, 'prompt': [{'type': 'text', 'text': text}]},
                    timeout=timeout or None,
                )
            )
            self._concurrent_steers.add(task)
            probe_wait = 0.02 if timeout is None else min(0.02, max(0.0, float(timeout)))
            if probe_wait > 0:
                await asyncio.wait({task}, timeout=probe_wait)
            else:
                await asyncio.sleep(0)
            if task.done():
                if task.cancelled():
                    self._concurrent_steers.discard(task)
                    return False
                exc = task.exception()
                if exc is not None:
                    self._concurrent_steers.discard(task)
                    if isinstance(exc, (RpcError, Closed, TimeoutError)):
                        self._no_steering = True
                    return False
            else:
                def _on_late_done(done_task: asyncio.Task[Any]) -> None:
                    if done_task.cancelled():
                        return
                    exc = done_task.exception()
                    if isinstance(exc, (RpcError, Closed, TimeoutError)):
                        self._no_steering = True
                task.add_done_callback(_on_late_done)
            self.emit([self.Event(steer_ack=text)])
            return True
        if decision.strategy == harness_steering.SteeringStrategy.NATIVE_STEER_RPC:
            steer_method = harness_steering.acp_native_steer_method(self._raw_init_result)
            try:
                await self.peer.request(
                    steer_method,
                    {'sessionId': self.session_id, 'prompt': [{'type': 'text', 'text': text}]},
                    timeout=timeout or None,
                )
            except (RpcError, Closed, TimeoutError):
                self._no_steering = True
                return False
            self.emit([self.Event(steer_ack=text)])
            return True
        if self._calls:
            return False
        entry = (text, asyncio.get_running_loop().create_future())
        self._follow_ups.append(entry)
        try:
            self.peer.notify('session/cancel', {'sessionId': self.session_id})
            return await asyncio.wait_for(asyncio.shield(entry[1]), timeout or None)
        except (Closed, TimeoutError):
            if entry in self._follow_ups:
                self._follow_ups.remove(entry)
            return bool(entry[1].done() and entry[1].result())

    def _close_open_calls(self) -> None:
        """Calls the cancelled prompt never finished: their cards say they stopped."""
        for cid in list(self._calls):
            card = self._card({'sessionUpdate': 'tool_call_update', 'toolCallId': cid, 'status': 'failed'})
            if card is not None:
                self.emit([self.Event(tool={**card, 'result': 'Stopped before it finished.'})])
        self._calls.clear()

    async def cancel(self) -> None:
        """Stop a turn that is still running (the chat was stopped)."""
        self._stopped = True
        for steer_task in list(self._concurrent_steers):
            if not steer_task.done():
                steer_task.cancel()
        if self.peer is not None and self.session_id and not self.finished and not self.peer.closed:
            try:
                self.peer.notify('session/cancel', {'sessionId': self.session_id})
            except Closed:
                pass



# --- Codex app-server ---------------------------------------------------------

# Codex clamps 'max' to 'xhigh' across one-shot and RPC, matching OpenAI / ChatGPT plan rules.
_CODEX_EFFORT_MAP = {
    'none': 'none', 'minimal': 'minimal', 'low': 'low', 'medium': 'medium',
    'high': 'high', 'xhigh': 'xhigh', 'max': 'xhigh',
}
CODEX_EFFORTS = frozenset(_CODEX_EFFORT_MAP)
# Codex asks (on-request), the person answers (not Codex's own auto reviewer).
_CODEX_ASKING = {'approvalPolicy': 'on-request', 'approvalsReviewer': 'user'}
_CODEX_NEVER = {'approvalPolicy': 'never'}


class CodexTurn:
    """One turn with ``codex app-server``: a thread per chat, approvals as cards."""

    def __init__(
        self,
        *,
        label: str,
        emit: Emit,
        approve: Approver | None,
        event_type: Any = None,
        mode: str = 'ask',
        ask_question: Any = None,
        already_initialized: bool = False,
    ):
        self.label = label
        self.mode = mode
        self._ask_question = ask_question
        self._already_initialized = already_initialized
        self._no_steering = False
        self.emit = emit
        self.approve = approve
        self.Event = event_type
        self.thread_id = ''
        self.turn_id = ''
        self._turn_started = False
        self.finished = False
        self.peer: Peer | None = None
        self._done: asyncio.Future | None = None
        self._files: dict[str, list[str]] = {}  # file change item id -> paths
        self._usage: dict[str, int] = {}
        self._open: dict[str, tuple[Any, Any, Any]] = {}  # item id -> (tool, input, server) still running
        self._reasoning_started: dict[str, float] = {}  # reasoning item id -> when it started

    async def on_request(self, method: str, params: Any) -> Any:
        params = params if isinstance(params, dict) else {}
        if method == 'item/commandExecution/requestApproval':
            network = params.get('networkApprovalContext')
            if isinstance(network, dict) and network:
                name, shown = 'Network access', {k: v for k, v in network.items() if isinstance(v, (str, int))}
            else:
                command = _command_text(params.get('command')) or 'a command'
                name, shown = 'Bash', {'command': command}
            return {'decision': 'accept' if await self._ask(name, shown) else 'decline'}
        if method == 'item/fileChange/requestApproval':
            paths = list(self._files.get(str(params.get('itemId') or ''), []))
            if params.get('grantRoot'):
                paths = [str(params['grantRoot'])]
            if not paths:
                allowed = await self._ask(f"{self.label} file change", {'reason': str(params.get('reason') or '')})
            else:
                allowed = True
                for path in paths:
                    if not await self._ask('Write', {'file_path': path}):
                        allowed = False
                        break
            return {'decision': 'accept' if allowed else 'decline'}
        if method == 'item/permissions/requestApproval':
            # More sandbox access for the rest of the turn: not granted; Codex
            # then asks for each command or change, which gets its own card.
            return {'permissions': {}, 'scope': 'turn'}
        if method == 'mcpServer/elicitation/request':
            return await harness_questions.handle_codex_elicitation(
                params,
                ask=self._ask_question,
                label=self.label,
            )
        raise RpcError(f'Method not found: {method}', -32601)

    async def _ask(self, name: str, shown: dict[str, Any]) -> bool:
        if self.approve is None:
            return False
        allowed, _why = await self.approve(name, shown)
        return bool(allowed)

    def on_notification(self, method: str, params: Any) -> None:
        if not isinstance(params, dict):
            return
        if method in ('item/started', 'item/completed', 'thread/tokenUsage/updated', 'error', 'turn/completed'):
            notif_thread = str(params.get('threadId') or '').strip()
            if self.thread_id:
                if notif_thread and notif_thread != self.thread_id:
                    return
            elif self.peer is not None:
                return
        if method in ('item/started', 'item/completed'):
            item = params.get('item') if isinstance(params.get('item'), dict) else {}
            kind = item.get('type')
            done = method == 'item/completed'
            iid = str(item.get('id') or '')
            if kind == 'fileChange':
                paths = [str(c.get('path')) for c in item.get('changes') or [] if isinstance(c, dict) and c.get('path')]
                self._files[iid] = paths
                if done:
                    failed = item.get('status') not in (None, 'completed')
                    self.emit([self.Event(tool=harness_tools.call(
                        iid, 'file_change', {'files': paths}, status='error' if failed else 'done',
                        result='The change was not made.' if failed else '\n'.join(paths)))])
            elif kind == 'commandExecution':
                params = {'command': _command_text(item.get('command'))}
                if not done:
                    self._open[iid] = ('command_execution', params, '')
                    self.emit([self.Event(tool=harness_tools.call(iid, 'command_execution', params))])
                else:
                    self._open.pop(iid, None)
                    failed = item.get('status') not in (None, 'completed') or int(item.get('exitCode') or 0) != 0
                    self.emit([self.Event(tool=harness_tools.call(
                        iid, 'command_execution', params, status='error' if failed else 'done',
                        result=item.get('aggregatedOutput')))])
            elif done and kind == 'agentMessage' and item.get('text'):
                self.emit([self.Event(text=str(item['text']).rstrip() + '\n\n')])
            elif kind == 'reasoning' and not done:
                self._reasoning_started[iid] = time.monotonic()
            elif done and kind == 'reasoning':
                # The summary comes once the reasoning is over: timed from the
                # item's own start, not from when the summary arrived.
                started = self._reasoning_started.pop(iid, None)
                ms = max(1, int((time.monotonic() - started) * 1000)) if started is not None else None
                summary = item.get('summary')
                text = '\n'.join(str(x) for x in summary) if isinstance(summary, list) else str(summary or '')
                if text.strip():
                    self.emit([self.Event(activity=text.strip() + '\n', thought_done=True, thought_ms=ms)])
            elif kind == 'mcpToolCall':
                server, tool, args = item.get('server'), item.get('tool'), item.get('arguments')
                if not done:
                    self._open[iid] = (tool, args, server)
                    self.emit([self.Event(tool=harness_tools.call(iid, tool, args, server=server))])
                else:
                    self._open.pop(iid, None)
                    failed, result = harness_tools.mcp_result(item)
                    self.emit([self.Event(tool=harness_tools.call(
                        iid, tool, args, server=server, status='error' if failed else 'done', result=result))])
            elif kind in ('collabAgentToolCall', 'collabToolCall'):
                tool, args, failed, result = harness_tools.codex_collab(item)
                if not done:
                    self._open[iid] = (tool, args, '')
                    self.emit([self.Event(tool=harness_tools.call(iid, tool, args))])
                else:
                    self._open.pop(iid, None)
                    self.emit([self.Event(tool=harness_tools.call(
                        iid, tool, args, status='error' if failed else 'done', result=result))])
            elif kind == 'webSearch':
                params = {'query': item.get('query') or ''}
                self.emit([self.Event(tool=harness_tools.call(
                    iid, 'web_search', params, status='done' if done else 'started'))])
        elif method == 'thread/tokenUsage/updated':
            usage = params.get('tokenUsage') if isinstance(params.get('tokenUsage'), dict) else {}
            last = usage.get('last') or {}
            if last:
                # The latest model call: how full the thread's context is.
                self.emit([self.Event(context=int(last.get('inputTokens') or 0),
                                      window=int(usage.get('modelContextWindow') or 0))])
            for ours, theirs in (('prompt_tokens', 'inputTokens'), ('completion_tokens', 'outputTokens'),
                                 ('cached_tokens', 'cachedInputTokens')):
                self._usage[ours] = self._usage.get(ours, 0) + int(last.get(theirs) or 0)
        elif method == 'account/rateLimits/updated':
            from cognitrix.usage import harness_limits

            rows = harness_limits.codex_windows(params.get('rateLimits') or {})
            if rows:
                self.emit([self.Event(limits=rows)])
        elif method == 'error':
            err = params.get('error') if isinstance(params.get('error'), dict) else {}
            if not params.get('willRetry') and err.get('message'):
                self.emit([self._error_event(err, err['message'])])
        elif method == 'turn/completed':
            turn = params.get('turn') if isinstance(params.get('turn'), dict) else {}
            notif_turn_id = str(turn.get('id') or params.get('turnId') or '').strip()
            if self.turn_id:
                if notif_turn_id and notif_turn_id != self.turn_id:
                    return
            elif self.peer is not None:
                if not self._turn_started or notif_turn_id:
                    return
            if turn.get('status') != 'completed':
                # Stopped or failed: calls still running didn't finish, so
                # their cards say so instead of closing as done with the turn.
                for iid, (tool, args, server) in list(self._open.items()):
                    self.emit([self.Event(tool=harness_tools.call(
                        iid, tool, args, server=server, status='error', result='Stopped before it finished.'))])
                self._open.clear()
            if turn.get('status') == 'failed':
                err = turn.get('error') if isinstance(turn.get('error'), dict) else {}
                self.emit([self._error_event(err, err.get('message') or 'Codex failed')])
            if self._done is not None and not self._done.done():
                self._done.set_result(turn.get('status'))

    def _error_event(self, err: dict[str, Any], message: str) -> Any:
        """Codex types its errors (codexErrorInfo): only usageLimitExceeded is the
        plan running out. A rateLimitExceeded is a throttle of seconds ("try
        again in 11.054s"), so its words must not mark the plan as out."""
        info = err.get('codexErrorInfo')
        kind = info if isinstance(info, str) else next(iter(info), '') if isinstance(info, dict) and info else ''
        if kind == 'usageLimitExceeded':
            return self.Event(error=_short(message, 400), limit_out=True)
        return self.Event(error=_short(message, 400), not_limit=bool(kind))

    async def run(self, peer: Peer, *, cwd: str, extra_dirs: list[str], model: str, effort: str = '',
                  resume: str | None, text: str, full_text: str, mcp_servers: list[dict[str, Any]],
                  writable_roots: list[str] | None = None, images: list[Any] | tuple[Any, ...] = ()) -> None:
        self.peer = peer
        # Where Codex may write without asking: not a folder with a read-only
        # folder inside it (harness.writable_roots); none at all -> it asks for every change.
        roots = [cwd, *extra_dirs] if writable_roots is None else list(writable_roots)
        self._done = asyncio.get_running_loop().create_future()
        try:
            if not self._already_initialized:
                await peer.request('initialize', {
                    'clientInfo': {'name': 'cognitrix', 'title': 'Cognitrix', 'version': '1'}}, timeout=120)
                peer.notify('initialized', {})
                self._already_initialized = True
            # 'full' runs ask about nothing, as their one-shot command didn't;
            # they are here so the person can steer them.
            asking = _CODEX_NEVER if self.mode == 'full' else _CODEX_ASKING
            if self.mode == 'full':
                sandbox, policy = 'danger-full-access', {'type': 'dangerFullAccess'}
            elif not roots:
                sandbox, policy = 'read-only', {'type': 'readOnly'}
            else:
                sandbox = 'workspace-write'
                policy = {'type': 'workspaceWrite', 'writableRoots': roots, 'networkAccess': False}
            thread_opts = {'cwd': cwd, 'sandbox': sandbox, **asking,
                           **({'model': model} if model else {})}
            if resume:
                def _bind_resumed_thread(res: Any) -> None:
                    tid = str(((res or {}).get('thread') or {}).get('id') or resume)
                    if tid:
                        self.thread_id = tid

                try:
                    opened = await _peer_request(
                        peer, 'thread/resume', {'threadId': resume, **thread_opts},
                        timeout=120, on_result=_bind_resumed_thread,
                    )
                    self.thread_id = str(((opened or {}).get('thread') or {}).get('id') or resume)
                except RpcError as exc:
                    logger.info('Codex could not resume thread %s (%s); starting a new one', resume, exc)
            if not self.thread_id:
                def _bind_new_thread(res: Any) -> None:
                    tid = str(((res or {}).get('thread') or {}).get('id') or '')
                    if tid:
                        self.thread_id = tid

                opened = await _peer_request(
                    peer, 'thread/start', thread_opts, timeout=120, on_result=_bind_new_thread,
                )
                self.thread_id = str(((opened or {}).get('thread') or {}).get('id') or '')
                if not self.thread_id:
                    raise RpcError('Codex did not start a thread')
                text = full_text
            self.emit([self.Event(session=self.thread_id)])
            codex_effort = _CODEX_EFFORT_MAP.get(effort)
            turn_opts = {
                'threadId': self.thread_id,
                **asking,
                'sandboxPolicy': policy,
                **({'effort': codex_effort} if codex_effort else {}),
            }
            pictures = [{'type': 'localImage', 'path': i.path} for i in images if getattr(i, 'inline', False)]

            def _bind_turn(res: Any) -> None:
                tid = str(((res or {}).get('turn') or {}).get('id') or '')
                if tid:
                    self.turn_id = tid

            self._turn_started = True
            try:
                started = await _peer_request(
                    peer, 'turn/start', {**turn_opts, 'input': [{'type': 'text', 'text': text}, *pictures]},
                    timeout=120, on_result=_bind_turn,
                )
            except RpcError as exc:
                if not pictures:
                    raise
                # An app-server that doesn't take local images: the message
                # still names their files, which Codex can open itself.
                logger.info('Codex did not take the attached images (%s); sending their paths only', exc)
                started = await _peer_request(
                    peer, 'turn/start', {**turn_opts, 'input': [{'type': 'text', 'text': text}]},
                    timeout=120, on_result=_bind_turn,
                )
            self.turn_id = str(((started or {}).get('turn') or {}).get('id') or '')
            await self._done
            if self._usage:
                self.emit([self.Event(usage=dict(self._usage))])
        finally:
            self.finished = True

    def can_steer(self) -> bool:
        return (self.peer is not None and not self.peer.closed and bool(self.turn_id) and not self.finished
                and not self._no_steering and self._done is not None and not self._done.done())

    async def steer(self, text: str, timeout: float | None = None) -> bool:
        """Add the person's message to the running turn (``turn/steer``): Codex
        reads it after its current step.

        Turned down (the turn just ended, or it is a review or compaction
        turn), it isn't tried again this turn. With no answer in time it is not
        tried again either, since Codex may have taken it: the message then
        waits for the turn's end rather than going twice."""
        if not self.can_steer():
            return False
        def taken(worked: bool) -> None:
            if worked:
                # Its output from here on answers the message: it goes under it.
                self.emit([self.Event(steer_ack=text)])
        try:
            await self.peer.request('turn/steer', {
                'threadId': self.thread_id, 'expectedTurnId': self.turn_id,
                'input': [{'type': 'text', 'text': text}]}, timeout=timeout or None, on_reply=taken)
        except (RpcError, Closed, TimeoutError) as exc:
            self._no_steering = True
            logger.info('Codex did not take a message mid-turn (%s); it waits for the turn to end', exc)
            return False
        return True

    async def cancel(self) -> None:
        if self.peer is not None and self.turn_id and not self.finished and not self.peer.closed:
            try:
                await self.peer.request('turn/interrupt', {'threadId': self.thread_id, 'turnId': self.turn_id},
                                        timeout=5)
            except (RpcError, Closed, TimeoutError):
                pass


def driver_for(
    key: str,
    *,
    label: str,
    emit: Emit,
    approve: Approver | None,
    lent: frozenset[str] = frozenset(),
    event_type: Any = None,
    mode: str = 'ask',
    cli_version: str | None = None,
    mcp_bridge: acp_protocol.McpOverAcpBridge | None = None,
    ask_question: Any = None,
    initialized_caps: acp_protocol.AcpCapabilities | None = None,
    raw_init_result: dict[str, Any] | None = None,
    already_initialized: bool = False,
    enable_mcp_over_acp: bool = False,
    auth_method: str | None = None,
    supports_elicitation: bool = True,
):
    """The protocol driver for one turn with this CLI."""
    if key == 'codex':
        return CodexTurn(
            label=label,
            emit=emit,
            approve=approve,
            event_type=event_type,
            mode=mode,
            ask_question=ask_question,
            already_initialized=already_initialized,
        )
    if is_acp_key(key):
        return AcpTurn(
            key=key,
            label=label,
            emit=emit,
            approve=approve,
            lent=lent,
            event_type=event_type,
            cli_version=cli_version,
            mcp_bridge=mcp_bridge,
            ask_question=ask_question,
            initialized_caps=initialized_caps,
            raw_init_result=raw_init_result,
            enable_mcp_over_acp=enable_mcp_over_acp,
            auth_method=auth_method,
            supports_elicitation=supports_elicitation,
        )
    raise ValueError(f'{key} has no protocol mode')
