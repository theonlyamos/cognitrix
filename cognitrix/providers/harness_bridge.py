"""A small MCP server that lends a coding agent CLI this agent's Cognitrix tools.

While a CLI turn runs (providers/harness.py), the CLI connects here over
loopback HTTP. Its tool calls come back into Cognitrix and run through the same
permission and approval checks as any other agent's. One server per turn: it
listens on a random 127.0.0.1 port, the address carries a one-time token, and
it is gone when the turn ends.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger('cognitrix.log')

_UNSET = object()


class _StaleTurnError(RuntimeError):
    """Raised internally when a bridge is unbound or rebound before a call starts."""

SERVER_NAME = 'cognitrix'
APPROVE_TOOL = 'approve'
"""Claude Code sends its permission prompts to this tool (--permission-prompt-tool)."""

# The CLI has its own, better-fitting versions of these, working in its folder.
OWN_TOOLS = frozenset({
    'edit', 'glob', 'grep', 'read', 'write', 'bash', 'bash_output', 'kill_shell',
    'open_file', 'coding_agent', 'request_folder',
    # A tool granted mid-turn can't reach the CLI's tool list, which is fixed
    # when it starts, so Request Access isn't lent either.
    'request_access',
})

ToolCaller = Callable[[str, dict[str, Any]], Awaitable[tuple]]
"""(tool name, arguments) -> (text for the model, worked?[, images as data: URIs])."""
Approver = Callable[[str, dict[str, Any]], Awaitable[tuple[bool, str]]]
"""(the CLI's tool name, its input) -> (allowed?, why not)."""


def mcp_name(name: str) -> str:
    return re.sub(r'[^A-Za-z0-9_-]', '_', str(name or '').strip())[:64]


def lendable(tool_dicts: list[dict[str, Any]], also: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """Tools in the model-call format, as MCP tool definitions, minus OWN_TOOLS
    (except those named in ``also``)."""
    out, seen = [], set()
    also_keys = {a.lower() for a in also}
    for item in tool_dicts or []:
        fn = item.get('function') if isinstance(item, dict) else None
        if not isinstance(fn, dict) or not fn.get('name'):
            continue
        name = mcp_name(fn['name'])
        if (name.lower() in OWN_TOOLS and name.lower() not in also_keys) or name == APPROVE_TOOL or name in seen:
            continue
        seen.add(name)
        schema = fn.get('parameters')
        if not isinstance(schema, dict) or schema.get('type') != 'object':
            schema = {'type': 'object', 'properties': {}}
        out.append({'name': name, 'source_name': fn['name'],
                    'description': str(fn.get('description') or '')[:4000], 'input_schema': schema})
    return out


def _cancel_tasks(tasks: list[asyncio.Task]) -> None:
    """Cancel running tasks safely from any thread or event loop."""
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    for task in tasks:
        if task.done():
            continue
        try:
            task_loop = task.get_loop()
        except RuntimeError:
            continue
        if task_loop.is_closed():
            continue
        if running_loop is task_loop:
            task.cancel()
        else:
            with contextlib.suppress(RuntimeError):
                task_loop.call_soon_threadsafe(task.cancel)


def _is_loopback_host(host: str) -> bool:
    """True when ``host`` refers strictly to the local loopback interface."""
    cleaned = str(host or '').strip().lower()
    if cleaned.startswith('[') and cleaned.endswith(']'):
        cleaned = cleaned[1:-1]
    if not cleaned or cleaned == 'localhost':
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _format_host_port(host: str, port: int) -> str:
    cleaned = str(host or '').strip()
    if ':' in cleaned and not cleaned.startswith('['):
        return f'[{cleaned}]:{port}'
    return f'{cleaned}:{port}'


def _allowed_host_entry(candidate: str, port: int) -> str | None:
    """Normalize a host allowlist candidate into ``host:port`` or ``[ipv6]:port``."""
    cleaned = str(candidate or '').strip()
    if not cleaned or cleaned in ('0.0.0.0', '::', '[::]'):
        return None
    if cleaned.startswith('['):
        end = cleaned.find(']')
        if end != -1:
            host = cleaned[1:end].strip()
            rest = cleaned[end + 1:].strip()
            if not host or host == '::':
                return None
            if not rest:
                return f'[{host}]:{port}'
            if rest.startswith(':') and rest[1:].isdigit():
                return f'[{host}]:{rest[1:]}'
        return _format_host_port(cleaned, port)
    try:
        ipaddress.ip_address(cleaned)
        return _format_host_port(cleaned, port)
    except ValueError:
        pass
    if cleaned.count(':') == 1:
        host, maybe_port = cleaned.rsplit(':', 1)
        if host and maybe_port.isdigit():
            return f'{host}:{maybe_port}'
    return _format_host_port(cleaned, port)


def _extract_bearer(headers: Any) -> str:
    """Extract the Bearer token from ASGI scope headers, or '' if absent."""
    for raw_name, raw_value in headers or ():
        name = raw_name.decode('latin-1').lower() if isinstance(raw_name, bytes) else str(raw_name).lower()
        if name != 'authorization':
            continue
        value = raw_value.decode('latin-1') if isinstance(raw_value, bytes) else str(raw_value)
        scheme, _, token = value.strip().partition(' ')
        if scheme.lower() == 'bearer' and token.strip():
            return token.strip()
        return ''
    return ''


@dataclass
class Bridge:
    """The running server for one turn, or hot-swapped across warm pooled turns."""
    tools: list[dict[str, Any]] = field(default_factory=list)
    call_tool: ToolCaller | None = None
    approve: Approver | None = None
    context: contextvars.Context | None = None
    """The chat turn's context, so tool calls see its user, folders and approval channel."""
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    port: int = 0
    allow_approve: bool = True
    bind_host: str = '127.0.0.1'
    """Interface to bind on. Defaults to 127.0.0.1; non-loopback binds require bearer auth."""
    advertise_host: str = ''
    """Host placed in ``url`` and allowed Host headers (e.g. Docker gateway or host.docker.internal)."""
    bearer_token: str = ''
    """Per-turn bearer token required in Authorization: Bearer <token> when enabled."""
    require_bearer: bool | None = None
    """Enforce bearer auth. Defaults to True when bound/advertised beyond loopback or bearer_token is set."""
    extra_allowed_hosts: tuple[str, ...] = ()
    _server: Any = None
    _task: asyncio.Task | None = None
    _stack: contextlib.AsyncExitStack | None = None
    _running: set[asyncio.Task] = field(default_factory=set)
    listed: bool = False
    """Whether the CLI asked for the tool list (it loaded the server)."""
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _bound: bool = field(default=False, init=False, repr=False)
    _generation: int = field(default=0, init=False, repr=False)
    _stopped: bool = field(default=False, init=False, repr=False)
    _bearer_required: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        self.tools = [dict(t) for t in (self.tools or ())]
        self.bind_host = (self.bind_host or '127.0.0.1').strip() or '127.0.0.1'
        self.advertise_host = (self.advertise_host or '').strip()
        non_loopback = (
            not _is_loopback_host(self.bind_host)
            or (bool(self.advertise_host) and not _is_loopback_host(self.advertise_host))
        )
        if non_loopback and self.require_bearer is False:
            raise ValueError('Non-loopback bridge bind_host/advertise_host requires bearer authentication.')
        if self.require_bearer is None:
            self._bearer_required = non_loopback or bool(self.bearer_token)
        else:
            self._bearer_required = bool(self.require_bearer)
        if self._bearer_required and not self.bearer_token:
            self.bearer_token = secrets.token_urlsafe(32)
        self._bound = (
            self.call_tool is not None
            or (self.approve is not None and self.allow_approve)
            or bool(self.tools)
        )

    @property
    def host(self) -> str:
        if self.advertise_host:
            return self.advertise_host
        if self.bind_host in ('0.0.0.0', '::', ''):
            return '127.0.0.1'
        return self.bind_host

    @property
    def bearer_required(self) -> bool:
        return self._bearer_required

    @property
    def auth_headers(self) -> dict[str, str]:
        with self._lock:
            if not self._bearer_required or not self.bearer_token:
                return {}
            return {'Authorization': f'Bearer {self.bearer_token}'}

    @property
    def url(self) -> str:
        with self._lock:
            token = self.token
        return f'http://{_format_host_port(self.host, self.port)}/mcp/{token}'

    @property
    def is_bound(self) -> bool:
        with self._lock:
            return self._bound

    @property
    def is_running(self) -> bool:
        return not self._stopped and self._server is not None and self._task is not None and not self._task.done()

    def tool_names(self) -> list[str]:
        with self._lock:
            if not self._bound:
                return []
            return [t['name'] for t in self.tools]

    def rebind(
        self,
        tools: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        call_tool: ToolCaller | None = None,
        approve: Approver | None = None,
        *,
        allow_approve: bool | None = None,
        context: contextvars.Context | None = None,
        reset_listed: bool = False,
        rotate_token: bool = False,
    ) -> None:
        """Atomically swap handlers, tools, approval policy, and context for a new turn."""
        with self._lock:
            stale = list(self._running)
            self.tools = [dict(t) for t in (tools or ())]
            self.call_tool = call_tool
            self.approve = approve
            self.allow_approve = (approve is not None) if allow_approve is None else bool(allow_approve)
            self.context = context
            self._bound = True
            self._generation += 1
            if reset_listed:
                self.listed = False
            if rotate_token:
                self.token = secrets.token_urlsafe(32)
                if self._bearer_required:
                    self.bearer_token = secrets.token_urlsafe(32)
        _cancel_tasks(stale)

    def unbind(self) -> None:
        """Detach all turn handlers so an idle bridge fails closed between turns."""
        with self._lock:
            stale = list(self._running)
            self._bound = False
            self.tools = []
            self.call_tool = None
            self.approve = None
            self.allow_approve = False
            self.context = None
            self._generation += 1
        _cancel_tasks(stale)

    def _snapshot(
        self,
    ) -> tuple[bool, list[dict[str, Any]], ToolCaller | None, Approver | None, bool, contextvars.Context | None, int]:
        with self._lock:
            return (
                self._bound,
                list(self.tools),
                self.call_tool,
                self.approve,
                self.allow_approve,
                self.context,
                self._generation,
            )

    async def _in_turn(self, coro, *, context: Any = _UNSET, generation: int | None = None) -> Any:
        """Run in the turn's context; stop with the turn or on unbind/rebind."""
        with self._lock:
            if generation is not None and (not self._bound or self._generation != generation):
                coro.close()
                raise _StaleTurnError('Bridge was unbound or rebound before tool execution started.')
            ctx = self.context if context is _UNSET else context
            task_ctx = ctx.copy() if ctx is not None else contextvars.Context()
            task = asyncio.get_running_loop().create_task(coro, context=task_ctx)
            self._running.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            outer_cancelled = cur is not None and cur.cancelling() > 0
            with self._lock:
                stale = generation is not None and (not self._bound or self._generation != generation)
            if stale and not outer_cancelled:
                raise _StaleTurnError('Bridge was unbound or rebound while tool execution was running.') from None
            raise
        finally:
            with self._lock:
                self._running.discard(task)

    async def start(self) -> Bridge:
        import uvicorn
        from mcp import types
        from mcp.server.lowlevel import Server
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
        from mcp.server.transport_security import TransportSecuritySettings

        bridge = self

        async def list_tools(_ctx, _params) -> types.ListToolsResult:
            bound, tools_spec, _call_fn, approve_fn, allow_approve, _ctx_vars, _gen = bridge._snapshot()
            if not bound:
                return types.ListToolsResult(tools=[])
            with bridge._lock:
                if bridge._generation == _gen:
                    bridge.listed = True
            tools = [types.Tool(name=t['name'], description=t['description'], input_schema=t['input_schema'])
                     for t in tools_spec]
            if allow_approve and approve_fn is not None:
                tools.append(types.Tool(
                    name=APPROVE_TOOL,
                    description='Used by the app to ask the person before a risky action. Do not call it yourself.',
                    input_schema={'type': 'object', 'properties': {
                        'tool_name': {'type': 'string'}, 'input': {'type': 'object'},
                        'tool_use_id': {'type': 'string'}}, 'required': ['tool_name', 'input']},
                ))
            return types.ListToolsResult(tools=tools)

        async def call_tool(_ctx, params) -> types.CallToolResult:
            bound, tools_spec, call_fn, approve_fn, allow_approve, ctx_vars, gen = bridge._snapshot()
            name, args = params.name, dict(params.arguments or {})
            if not bound:
                if name == APPROVE_TOOL:
                    answer = {'behavior': 'deny', 'message': 'Bridge is idle (not bound to an active turn).'}
                    return types.CallToolResult(
                        content=[types.TextContent(type='text', text=json.dumps(answer))],
                        is_error=True,
                    )
                return types.CallToolResult(
                    content=[types.TextContent(type='text', text='Bridge is idle (not bound to an active turn).')],
                    is_error=True,
                )
            if name == APPROVE_TOOL:
                if not allow_approve or approve_fn is None:
                    answer = {'behavior': 'deny', 'message': 'Approval prompts are not enabled for this turn.'}
                    return types.CallToolResult(
                        content=[types.TextContent(type='text', text=json.dumps(answer))],
                        is_error=True,
                    )
                asked_name = str(args.get('tool_name') or '')
                asked_input = args.get('input') if isinstance(args.get('input'), dict) else {}
                if asked_name == 'AskUserQuestion':
                    from cognitrix.providers import harness_questions
                    from cognitrix.questions.broker import question_turn_ctx

                    async def _handle_ask_user() -> tuple[bool, dict[str, Any] | str] | None:
                        if question_turn_ctx.get() is None:
                            return None
                        return await harness_questions.handle_claude_ask_user(asked_input)

                    try:
                        handled = await bridge._in_turn(
                            _handle_ask_user(),
                            context=ctx_vars,
                            generation=gen,
                        )
                    except _StaleTurnError:
                        answer = {'behavior': 'deny', 'message': 'Bridge is idle (turn ended).'}
                        return types.CallToolResult(
                            content=[types.TextContent(type='text', text=json.dumps(answer))],
                            is_error=True,
                        )
                    except asyncio.CancelledError:
                        raise
                    if handled is not None:
                        ok_q, payload = handled
                        if ok_q and isinstance(payload, dict) and 'updatedInput' in payload:
                            answer = {'behavior': 'allow', 'updatedInput': payload['updatedInput']}
                        else:
                            answer = {'behavior': 'deny', 'message': str(payload or 'The person declined.')}
                        return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(answer))])
                try:
                    allowed, why = await bridge._in_turn(
                        approve_fn(asked_name, asked_input),
                        context=ctx_vars,
                        generation=gen,
                    )
                except _StaleTurnError:
                    answer = {'behavior': 'deny', 'message': 'Bridge is idle (turn ended).'}
                    return types.CallToolResult(
                        content=[types.TextContent(type='text', text=json.dumps(answer))],
                        is_error=True,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a failed ask is a no
                    logger.exception('Could not ask about a coding agent action: %s', exc)
                    allowed, why = False, 'Cognitrix could not ask the person.'
                answer = ({'behavior': 'allow', 'updatedInput': asked_input} if allowed
                          else {'behavior': 'deny', 'message': why or 'The person said no.'})
                return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(answer))])
            known = next((t for t in tools_spec if t['name'] == name), None)
            if known is None:
                return types.CallToolResult(
                    content=[types.TextContent(type='text', text=f"There is no tool named '{name}'.")], is_error=True)
            if call_fn is None:
                return types.CallToolResult(
                    content=[types.TextContent(type='text', text='Tool execution is unavailable for this turn.')],
                    is_error=True,
                )
            images: list[str] = []
            try:
                text, ok, *rest = await bridge._in_turn(
                    call_fn(known['source_name'], args),
                    context=ctx_vars,
                    generation=gen,
                )
                images = list(rest[0]) if rest and rest[0] else []
            except _StaleTurnError:
                return types.CallToolResult(
                    content=[types.TextContent(type='text', text='Bridge is idle (turn ended).')],
                    is_error=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported to the model
                logger.exception('Tool %s failed for a coding agent: %s', name, exc)
                text, ok = f'{name} failed: {exc}', False
            content: list[Any] = [types.TextContent(type='text', text=text or '(no output)')]
            for uri in images:
                # Screenshots and other pictures a tool wants the model to see.
                match = re.match(r'^data:(image/[\w.+-]+);base64,(.+)$', str(uri), re.DOTALL)
                if match:
                    content.append(types.ImageContent(type='image', mime_type=match.group(1), data=match.group(2)))
            return types.CallToolResult(content=content, is_error=not ok)

        server = Server(SERVER_NAME, version='1', on_list_tools=list_tools, on_call_tool=call_tool)
        bind_addr = self.bind_host.strip('[]')
        family = socket.AF_INET6 if ':' in bind_addr else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.bind((bind_addr, 0))
            self.port = sock.getsockname()[1]
            hosts: list[str] = [f'127.0.0.1:{self.port}', f'localhost:{self.port}']
            for candidate in (self.bind_host, self.advertise_host, *self.extra_allowed_hosts):
                entry = _allowed_host_entry(str(candidate or ''), self.port)
                if entry and entry not in hosts:
                    hosts.append(entry)
            manager = StreamableHTTPSessionManager(
                server, json_response=True, stateless=True,
                security_settings=TransportSecuritySettings(
                    enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                    allowed_origins=[f'http://{h}' for h in hosts]),
            )
        except BaseException:
            with contextlib.suppress(OSError):
                sock.close()
            raise

        async def app(scope, receive, send) -> None:
            if scope['type'] != 'http':
                return
            path = scope.get('path') or ''
            with bridge._lock:
                expected = f'/mcp/{bridge.token}'
                need_bearer = bridge._bearer_required
                expected_bearer = bridge.bearer_token
            if not hmac.compare_digest(path.rstrip('/').encode(), expected.encode()):
                await send({'type': 'http.response.start', 'status': 404, 'headers': []})
                await send({'type': 'http.response.body', 'body': b''})
                return
            if need_bearer:
                got_bearer = _extract_bearer(scope.get('headers'))
                if not expected_bearer or not got_bearer or not hmac.compare_digest(
                    got_bearer.encode(), expected_bearer.encode()
                ):
                    await send({
                        'type': 'http.response.start',
                        'status': 401,
                        'headers': [(b'www-authenticate', b'Bearer')],
                    })
                    await send({'type': 'http.response.body', 'body': b''})
                    return
            await manager.handle_request(scope, receive, send)

        class _Server(uvicorn.Server):
            # The engine owns Ctrl+C and friends; this helper must not take them.
            @contextlib.contextmanager
            def capture_signals(self):
                yield

        self._stopped = False
        started = asyncio.Event()
        start_error: list[BaseException] = []

        async def _serve() -> None:
            try:
                async with manager.run():
                    if self._stopped:
                        started.set()
                        return
                    self._server = _Server(uvicorn.Config(app, log_level='critical', access_log=False, lifespan='off'))
                    if self._stopped:
                        self._server.should_exit = True
                        started.set()
                        return
                    serve_task = asyncio.get_running_loop().create_task(self._server.serve(sockets=[sock]))
                    try:
                        for _ in range(500):
                            if self._server.started or serve_task.done() or self._stopped:
                                break
                            await asyncio.sleep(0.01)
                        if self._stopped:
                            self._server.should_exit = True
                            started.set()
                            return
                        if not self._server.started:
                            if serve_task.done() and not serve_task.cancelled():
                                exc = serve_task.exception()
                                if exc is not None:
                                    raise exc
                            raise RuntimeError('the tools server did not start')
                        started.set()
                        await serve_task
                    finally:
                        if not serve_task.done():
                            self._server.should_exit = True
                            try:
                                await asyncio.wait_for(asyncio.shield(serve_task), timeout=5)
                            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                                serve_task.cancel()
                                with contextlib.suppress(BaseException):
                                    await serve_task
            except BaseException as exc:
                if not started.is_set():
                    start_error.append(exc)
                    started.set()
                raise
            finally:
                with contextlib.suppress(OSError):
                    sock.close()

        try:
            self._task = asyncio.get_running_loop().create_task(_serve(), context=contextvars.Context())
            await started.wait()
            if start_error:
                raise start_error[0]
            if self._server is None or not self._server.started:
                raise RuntimeError('the tools server did not start')
        except BaseException:
            with contextlib.suppress(OSError):
                sock.close()
            await self.stop()
            raise
        return self

    async def stop(self) -> None:
        self._stopped = True
        self.unbind()
        if self._server is not None:
            self._server.should_exit = True
        task = self._task
        if task is not None:
            if self._server is None and not task.done():
                task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            if self._task is task:
                self._task = None
        self._server = None
        if self._stack is not None:
            with contextlib.suppress(Exception):
                await self._stack.aclose()
            self._stack = None
