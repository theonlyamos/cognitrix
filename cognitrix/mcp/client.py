"""
Dynamic MCP client for connecting to multiple server types.
Handles STDIO, SSE, and HTTP MCP server connections.
"""

import asyncio
import logging
import platform
import shutil
from contextlib import AsyncExitStack
from typing import Any

from cognitrix.common.lazy import lazy_module

# Import the server manager and status tracking
from cognitrix.mcp.server_manager import MCPServerConfig, MCPTransportType
from cognitrix.mcp.status import update_connection_status

# The MCP SDK loads several hundred modules. It is imported on the first
# connection to a server (or by the warm-up right after start), not when the
# app starts: most chats never connect to one.
httpx2 = lazy_module('httpx2')
_mcp = lazy_module('mcp')
_mcp_sse = lazy_module('mcp.client.sse')
_mcp_stdio = lazy_module('mcp.client.stdio')
_mcp_http = lazy_module('mcp.client.streamable_http')
_mcp_httpx = lazy_module('mcp.shared._httpx_utils')

logger = logging.getLogger('cognitrix.log')

# A hung/slow MCP server must not wedge the agent turn (and the shared event
# loop) forever. Cap every server call.
DEFAULT_MCP_TIMEOUT = 30


def connect_timeout(server_config: MCPServerConfig) -> float:
    """Seconds to wait for this server to connect: its own setting, else the default."""
    try:
        seconds = float(server_config.timeout or DEFAULT_MCP_TIMEOUT)
    except (TypeError, ValueError):
        seconds = DEFAULT_MCP_TIMEOUT
    return max(5.0, min(seconds, 300.0))


# Longest wait for a connection's owner to finish closing it.
CLOSE_TIMEOUT = 10.0


class _Owner:
    """The task that owns one connection, and how to talk to it."""

    __slots__ = ('opened', 'closing', 'task')

    def __init__(self, opened: asyncio.Future, closing: asyncio.Event):
        self.opened = opened    # set to True / False once connecting is over
        self.closing = closing  # set to ask the owner to close
        self.task: asyncio.Task | None = None


def read_timeout(config: Any) -> float | None:
    """Longest wait for the next message from a remote server; None for no limit.

    A tool call can stay silent for as long as it is allowed to run, so this
    follows the server's own tool time limit, or the app's.
    """
    own = float(getattr(config, 'tool_timeout', None) or 0)
    if own:
        return max(own + 30.0, 300.0)
    from cognitrix.agents.base import tool_timeout_seconds

    limit = tool_timeout_seconds()
    return max(limit + 30.0, 300.0) if limit else None


def _looks_stopped(error: BaseException) -> bool:
    """Whether a failed call means the server's connection is gone, not that the call was wrong."""
    import anyio

    if isinstance(error, (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream,
                          BrokenPipeError, ConnectionError)):
        return True
    return 'connection closed' in str(error).lower()

# Tell servers this client can show their screens (MCP Apps). Servers only
# attach UI to tools for clients that say so.
UI_EXTENSION = 'io.modelcontextprotocol/ui'
UI_MIME_TYPE = 'text/html;profile=mcp-app'
CLIENT_EXTENSIONS = {UI_EXTENSION: {'mimeTypes': [UI_MIME_TYPE]}}


def tool_ui(meta: Any) -> dict[str, Any] | None:
    """The screen a tool declares in its ``_meta``, or None.

    ``_meta.ui.resourceUri`` (and the older flat ``_meta["ui/resourceUri"]``)
    must be a ``ui://`` address. ``visibility`` says who may call the tool:
    ``model`` (the agent), ``app`` (its screen), or both (the default).
    """
    if not isinstance(meta, dict):
        return None
    ui = meta.get('ui') if isinstance(meta.get('ui'), dict) else {}
    uri = ui.get('resourceUri') or meta.get('ui/resourceUri')
    visibility = ui.get('visibility')
    if not isinstance(visibility, list) or not visibility:
        visibility = ['model', 'app']
    visibility = [v for v in visibility if v in ('model', 'app')] or ['model', 'app']
    if not isinstance(uri, str) or not uri.startswith('ui://') or len(uri) > 2000:
        return {'resource_uri': '', 'visibility': visibility} if 'visibility' in ui else None
    return {'resource_uri': uri, 'visibility': visibility}

class DynamicMCPClient:
    """Dynamic MCP client that can connect to multiple server types"""

    def __init__(self):
        self.sessions: dict[str, Any] = {}  # server name -> mcp.ClientSession
        self.exit_stacks: dict[str, AsyncExitStack] = {}
        self.connections: dict[str, Any] = {}
        # connection key -> tool name -> MCP tool annotations (readOnlyHint,
        # destructiveHint, ...), filled by list_tools.
        self.tool_annotations: dict[str, dict[str, dict[str, Any]]] = {}
        # connection key -> tool name -> the tool's screen (MCP Apps), as
        # {'resource_uri', 'visibility'}; only tools that have one.
        self.tool_ui: dict[str, dict[str, dict[str, Any]]] = {}
        # Local servers that stopped and are set not to start again by
        # themselves (cleared when someone connects them by hand).
        self.stopped: set[str] = set()
        # One recovery at a time per server (see _recover).
        self._recovering: dict[str, asyncio.Lock] = {}
        # connection key -> the task that owns that connection (see _own_connection).
        self._owners: dict[str, _Owner] = {}
        # connection key -> how many times its settings changed (see settings_changed).
        self._revisions: dict[str, int] = {}

    def revision(self, server_name: str) -> int:
        """A number that changes each time the server's settings do."""
        return self._revisions.get(server_name, 0)

    def settings_changed(self, server_name: str) -> None:
        """The server was edited, turned off or removed.

        Whoever read its settings before this (and passes the ``revision``
        they saw to ``connect_to_server``) is refused, so a connection can't
        start from settings that are no longer the saved ones.
        """
        self._revisions[server_name] = self.revision(server_name) + 1

    async def connect_to_server(self, server_config: MCPServerConfig, *, revision: int | None = None) -> bool:
        """Connect to an MCP server based on its configuration.

        ``revision`` is what ``revision()`` returned before the caller read
        the server's settings; the connection is refused if they changed since.
        """
        try:
            if revision is not None and revision != self.revision(server_config.key):
                logger.info(f"Not connecting to {server_config.name}: its settings changed")
                return False
            if server_config.key in self.sessions:
                logger.warning(f"Already connected to server: {server_config.name}")
                update_connection_status(server_config.key, True, {'transport': server_config.transport.value})
                return True

            if server_config.transport not in (MCPTransportType.STDIO, MCPTransportType.SSE, MCPTransportType.HTTP):
                logger.error(f"Unsupported transport type: {server_config.transport}")
                success = False
            else:
                success = await self._open(server_config)

            # Update global connection status
            update_connection_status(server_config.key, success, {
                'transport': server_config.transport.value,
                'description': server_config.description
            })

            return success

        except Exception as e:
            logger.error(f"Error connecting to server {server_config.name}: {e}")
            update_connection_status(server_config.key, False, {'error': str(e)})
            return False

    async def _open(self, server_config: MCPServerConfig) -> bool:
        """Have a task of its own open the connection, and wait for it to be ready.

        Whoever asks first (a web request, an agent's turn, a task run) only
        waits here. A second caller that arrives meanwhile waits for the same
        connection instead of starting another.
        """
        key = server_config.key
        owner = self._owners.get(key)
        loop = asyncio.get_running_loop()
        # An owner left over from another event loop can't be waited on from this one.
        if owner is None or owner.task.done() or owner.task.get_loop() is not loop:
            owner = _Owner(loop.create_future(), asyncio.Event())
            owner.task = asyncio.create_task(self._own_connection(server_config, owner), name=f'mcp:{server_config.name}')
            self._owners[key] = owner
            mine = True
        else:
            mine = False
        try:
            return bool(await asyncio.shield(owner.opened))
        except asyncio.CancelledError:
            # The caller gave up while it was still connecting: stop the attempt it started.
            if mine and not owner.opened.done():
                owner.task.cancel()
            raise

    async def _own_connection(self, server_config: MCPServerConfig, owner: _Owner) -> None:
        """Open one connection, keep it until asked to close, and close it. All in this task.

        The MCP SDK's transports tie their clean-up to the task that opened
        them. Opened inside a web request they outlived it (an error was
        logged when the request ended), and closing from another task could
        cancel the one that opened it. With one owner per connection, opening
        and closing always happen here, and callers only signal and wait.
        """
        key = server_config.key
        success = False
        stack = AsyncExitStack()
        try:
            if server_config.transport == MCPTransportType.STDIO:
                opened = await self._connect_stdio(server_config, stack)
            elif server_config.transport == MCPTransportType.SSE:
                opened = await self._connect_sse(server_config, stack)
            else:
                opened = await self._connect_http(server_config, stack)
            if opened is not None:
                if self._owners.get(key) is owner and not owner.closing.is_set():
                    # Still the connection that was asked for: make it the live one.
                    session, details = opened
                    self.exit_stacks[key] = stack
                    self.sessions[key] = session
                    self.connections[key] = details
                    success = True
                    logger.info(f"Connected to {details['type'].upper()} MCP server: {server_config.name}")
                else:
                    # The server was edited, turned off or removed while this
                    # was connecting. It must not become the live connection
                    # with the settings it started from.
                    logger.info(f"Dropping the connection to {server_config.name}: it was closed while starting")
                    try:
                        await stack.aclose()
                    except BaseException as e:
                        logger.debug(f"Closing the unused connection to {server_config.name}: {e!r}")
        except BaseException as e:  # a cancelled attempt: _connect_failed already cleaned up
            logger.debug(f"Connecting to {server_config.name} was stopped: {e!r}")
        finally:
            if not owner.opened.done():
                owner.opened.set_result(success)
        if not success:
            if self._owners.get(key) is owner:
                del self._owners[key]
            return
        try:
            await owner.closing.wait()
        except asyncio.CancelledError:
            # The transport ended by itself (the server stopped), or the app is
            # shutting down. Either way what was opened is closed below. The
            # session stays listed so the next call sees it is dead and
            # recovers by the server's rules (see _recover).
            pass
        finally:
            if self.exit_stacks.get(key) is stack:
                del self.exit_stacks[key]
            try:
                await stack.aclose()
            except BaseException as e:
                logger.debug(f"Closing the connection to {server_config.name}: {e!r}")
            if self._owners.get(key) is owner:
                del self._owners[key]

    async def _connect_stdio(self, server_config: MCPServerConfig, exit_stack: AsyncExitStack) -> tuple[Any, dict[str, Any]] | None:
        """Connect to a STDIO MCP server"""
        try:
            # Validate required fields
            if not server_config.command:
                logger.error(f"Command is required for STDIO server {server_config.name}")
                return None

            # Handle Windows-specific command resolution
            command = server_config.command
            args = server_config.args or []

            # On Windows, handle commands like 'npx' that need shell resolution
            if platform.system() == "Windows":
                # Common Node.js commands that need .cmd extension on Windows
                node_commands = ['npm', 'npx', 'node', 'yarn', 'pnpm']
                if command in node_commands:
                    # Try with .cmd extension first
                    cmd_path = shutil.which(f"{command}.cmd")
                    if cmd_path:
                        logger.info(f"Resolved Windows command '{command}' to '{cmd_path}'")
                        command = cmd_path
                    else:
                        # Fallback to original command
                        cmd_path = shutil.which(command)
                        if cmd_path:
                            logger.info(f"Resolved Windows command '{command}' to '{cmd_path}'")
                            command = cmd_path
                        else:
                            logger.warning(f"Command '{command}' not found in PATH, trying as-is")

            # Prepare server parameters
            server_params = _mcp.StdioServerParameters(
                command=command,
                args=args,
                env=server_config.env,
                cwd=server_config.working_directory or None,
            )

            # Start the server, open the session and run the handshake under a
            # timeout — a broken/hung server must not block the event loop.
            # Use asyncio.timeout (NOT wait_for): wait_for runs its coroutine in a
            # separate child task, but these anyio context managers bind their
            # cancel scopes to the entering task, so exit_stack.aclose() (on
            # disconnect or the error path below) would then run in a different
            # task and raise "cancel scope in a different task". asyncio.timeout
            # cancels the current task, keeping enter and exit on the same task.
            async with asyncio.timeout(connect_timeout(server_config)):
                stdio_transport = await exit_stack.enter_async_context(
                    _mcp_stdio.stdio_client(server_params)
                )
                read_stream, write_stream = stdio_transport
                session = await exit_stack.enter_async_context(
                    _mcp.ClientSession(read_stream, write_stream, extensions=CLIENT_EXTENSIONS)
                )
                await session.initialize()

            return session, {'type': 'stdio', 'config': server_config, 'streams': (read_stream, write_stream)}

        except BaseException as e:
            return await self._connect_failed(server_config, 'STDIO', e, exit_stack)

    async def _connect_failed(
        self, server_config: MCPServerConfig, kind: str, error: BaseException, stack: AsyncExitStack,
    ) -> None:
        """Clean up after a connection that didn't open. Returns None, or re-raises a real cancellation.

        When a server can't be reached, the SDK transport's own task group
        cancels the task that is connecting. That arrives here as a
        CancelledError, not as an ordinary error. Closing what was opened, in
        this same task, settles that cancellation; without it the caller (a
        web request, an agent's turn) was cancelled along with the connection.
        """
        if isinstance(error, asyncio.CancelledError):
            logger.info(f"Stopped connecting to {kind} server {server_config.name}")
        else:
            logger.error(f"Error connecting to {kind} server {server_config.name}: {error!r}")
        try:
            await stack.aclose()
        except BaseException as close_error:
            logger.debug(f"Closing the failed connection to {server_config.name}: {close_error!r}")
        if isinstance(error, Exception):
            return None
        task = asyncio.current_task()
        if isinstance(error, asyncio.CancelledError) and task is not None and not task.cancelling():
            return None  # the transport's own cancellation, now settled
        raise error

    async def _connect_sse(self, server_config: MCPServerConfig, exit_stack: AsyncExitStack) -> tuple[Any, dict[str, Any]] | None:
        """Connect to an SSE MCP server"""
        try:
            # Validate required fields
            if not server_config.url:
                logger.error(f"URL is required for SSE server {server_config.name}")
                return None

            # Connect, open the session and run the handshake under a timeout —
            # a slow/unreachable endpoint must not block the event loop.
            # asyncio.timeout (not wait_for) keeps this on the current task so the
            # anyio context managers are closed on the same task they're entered
            # (see the STDIO path for the full rationale).
            async with asyncio.timeout(connect_timeout(server_config)):
                # The SDK's own limits (5 seconds to connect, 5 minutes between
                # messages) would otherwise undercut the server's settings.
                sse_transport = await exit_stack.enter_async_context(
                    _mcp_sse.sse_client(
                        url=server_config.url, headers=server_config.headers or None,
                        timeout=connect_timeout(server_config),
                        sse_read_timeout=read_timeout(server_config) or 86400.0,
                    )
                )
                read_stream, write_stream = sse_transport
                session = await exit_stack.enter_async_context(
                    _mcp.ClientSession(read_stream, write_stream, extensions=CLIENT_EXTENSIONS)
                )
                await session.initialize()

            return session, {'type': 'sse', 'config': server_config, 'url': server_config.url}

        except BaseException as e:
            return await self._connect_failed(server_config, 'SSE', e, exit_stack)

    async def _connect_http(self, server_config: MCPServerConfig, exit_stack: AsyncExitStack) -> tuple[Any, dict[str, Any]] | None:
        """Connect to an HTTP MCP server"""
        try:
            # Validate required fields
            if not server_config.url:
                logger.error(f"URL is required for HTTP server {server_config.name}")
                return None

            # Prepare headers
            headers = server_config.headers or {}

            # Connect, open the session and run the handshake under a timeout —
            # a slow/unreachable endpoint must not block the event loop.
            # asyncio.timeout (not wait_for) keeps this on the current task so the
            # anyio context managers are closed on the same task they're entered
            # (see the STDIO path for the full rationale).
            async with asyncio.timeout(connect_timeout(server_config)):
                # mcp 2.x takes headers via a pre-built client; the transport
                # owns its lifecycle only when it creates the client itself.
                http_client = await exit_stack.enter_async_context(
                    _mcp_httpx.create_mcp_http_client(headers=headers, timeout=httpx2.Timeout(
                        connect_timeout(server_config), read=read_timeout(server_config),
                    ))
                )
                read_stream, write_stream = await exit_stack.enter_async_context(
                    _mcp_http.streamable_http_client(server_config.url, http_client=http_client)
                )
                session = await exit_stack.enter_async_context(
                    _mcp.ClientSession(read_stream, write_stream, extensions=CLIENT_EXTENSIONS)
                )
                await session.initialize()

            return session, {'type': 'http', 'config': server_config, 'url': server_config.url, 'headers': headers}

        except BaseException as e:
            return await self._connect_failed(server_config, 'HTTP', e, exit_stack)

    async def disconnect_from_server(self, server_name: str) -> bool:
        """Disconnect from a specific server"""
        # Forget the session before waiting on the close. A call still waiting
        # on this server fails while it closes; it then finds its session is no
        # longer the current one and must not start the server again.
        self.sessions.pop(server_name, None)
        self.connections.pop(server_name, None)
        self.tool_annotations.pop(server_name, None)
        self.tool_ui.pop(server_name, None)
        ok = True
        owner = self._owners.pop(server_name, None)
        if owner is not None and not owner.task.done() and owner.task.get_loop() is not asyncio.get_running_loop():
            # Left over from another event loop (shutdown): it can only be cancelled.
            if not owner.task.get_loop().is_closed():
                owner.task.get_loop().call_soon_threadsafe(owner.task.cancel)
            owner = None
        if owner is not None and not owner.task.done():
            # The owning task does the closing; this one only asks and waits.
            try:
                owner.closing.set()
                if not owner.opened.done():
                    # Still starting (a slow command, a handshake): stop it now
                    # instead of letting it finish and come up after all.
                    owner.task.cancel()
                if owner.task is not asyncio.current_task():
                    await asyncio.wait_for(asyncio.shield(owner.task), timeout=CLOSE_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # Too slow to close, or from another event loop (shutdown).
                logger.error(f"Error disconnecting from server {server_name}: {e!r}")
                owner.task.cancel()
                ok = False
        update_connection_status(server_name, False)
        logger.info(f"Disconnected from MCP server: {server_name}")
        return ok

    async def disconnect_all(self):
        """Disconnect from all servers"""
        server_names = list({*self.sessions.keys(), *self._owners.keys()})
        for server_name in server_names:
            await self.disconnect_from_server(server_name)

    def is_read_only(self, server_name: str, tool_name: str) -> bool | None:
        """Whether the server marked this tool read-only (readOnlyHint).

        None when the tool hasn't been listed yet, so callers can treat an
        unknown tool as one that may change data.
        """
        tools = self.tool_annotations.get(server_name)
        if tools is None or tool_name not in tools:
            return None
        return bool(tools[tool_name].get('readOnlyHint'))

    def is_connected(self, server_name: str) -> bool:
        """Check if connected to a specific server"""
        return server_name in self.sessions

    def get_connected_servers(self) -> list[str]:
        """Get list of connected server names"""
        return list(self.sessions.keys())

    async def list_tools(self, server_name: str, *, _retry: bool = True) -> list[dict[str, Any]] | None:
        """List tools available on a specific server"""
        if server_name not in self.sessions:
            logger.error(f"Not connected to server: {server_name}")
            return None

        session = self.sessions[server_name]
        try:
            response = await asyncio.wait_for(session.list_tools(), timeout=DEFAULT_MCP_TIMEOUT)
            tools = []
            annotations: dict[str, dict[str, Any]] = {}
            screens: dict[str, dict[str, Any]] = {}
            for tool in response.tools:
                notes = getattr(tool, 'annotations', None)
                notes = notes.model_dump(exclude_none=True, by_alias=True) if hasattr(notes, 'model_dump') else {}
                annotations[tool.name] = notes
                info = {
                    'name': tool.name,
                    'description': tool.description,
                    'input_schema': dict(tool.input_schema) if tool.input_schema else {},
                    'annotations': notes,
                }
                ui = tool_ui(getattr(tool, 'meta', None))
                if ui:
                    screens[tool.name] = ui
                    info['ui'] = ui
                tools.append(info)
            self.tool_annotations[server_name] = annotations
            self.tool_ui[server_name] = screens
            return tools
        except TimeoutError:
            logger.error(f"Timeout listing tools for server {server_name} after {DEFAULT_MCP_TIMEOUT}s")
            return None
        except Exception as e:
            logger.error(f"Error listing tools for server {server_name}: {e}")
            if _retry and _looks_stopped(e):
                # The connection died while idle. Listing is safe to repeat,
                # so connect afresh and ask once more.
                if await self._recover(server_name, session, remote=True) in ('restarted', 'replaced'):
                    return await self.list_tools(server_name, _retry=False)
            return None

    async def call_tool(self, server_name: str, tool_name: str, arguments: dict[str, Any]) -> Any | None:
        """Call a tool on a specific server"""
        if server_name not in self.sessions:
            logger.error(f"Not connected to server: {server_name}")
            return None

        session = self.sessions[server_name]
        config = (self.connections.get(server_name) or {}).get('config')
        try:
            # A call may run as long as any other tool call (the setting, 15
            # minutes by default): the 30 seconds used for connecting cut off
            # browser tools, database queries and builds.
            from cognitrix.agents.base import tool_timeout_seconds

            # The server's own limit (Advanced settings) wins over the app-wide one.
            limit = float(getattr(config, 'tool_timeout', None) or 0) or tool_timeout_seconds()
            result = await asyncio.wait_for(
                session.call_tool(tool_name, arguments), timeout=limit
            )
            content = ToolContent(getattr(result, 'content', None) or [])
            content.result = result
            return content
        except TimeoutError:
            logger.error(f"Timeout calling tool {tool_name} on {server_name} after {limit:g}s")
            return f"Error: MCP tool '{tool_name}' timed out after {limit:g}s"
        except Exception as e:
            logger.error(f"Error calling tool {tool_name} on server {server_name}: {e}")
            if _looks_stopped(e):
                return await self._after_stop(server_name, tool_name, session, config)
            return None

    async def _recover(self, server_name: str, session: Any, *, remote: bool = False) -> str:
        """A call on ``session`` found the connection gone: drop it, and start a local server again.

        One recovery per server at a time, and only for the connection that is
        still the current one. What happened comes back as one word:

        - ``closed``: someone disconnected it on purpose (edited, turned off or
          removed in Settings). Nothing is started.
        - ``replaced``: another call already connected afresh.
        - ``stopped``: a local server set not to start again. It stays stopped.
        - ``restarted`` / ``failed``: it was (or couldn't be) connected again.
        - ``dropped``: a remote server; it reconnects on the next call unless
          ``remote`` asks to reconnect now.
        """
        lock = self._recovering.setdefault(server_name, asyncio.Lock())
        async with lock:
            current = self.sessions.get(server_name)
            if current is not session:
                return 'replaced' if current is not None else 'closed'
            config = (self.connections.get(server_name) or {}).get('config')
            await self.disconnect_from_server(server_name)
            if config is None:
                return 'closed'
            local = getattr(config, 'transport', None) == MCPTransportType.STDIO
            if local and not getattr(config, 'restart', True):
                self.stopped.add(server_name)
                return 'stopped'
            if not local and not remote:
                return 'dropped'
            return 'restarted' if await self.connect_to_server(config) else 'failed'

    async def _after_stop(self, server_name: str, tool_name: str, session: Any, config: Any) -> str:
        """A server's connection died mid-call. Says what happened to it.

        The call is not repeated here: it may have run before the server
        stopped, so the agent decides whether to try again.
        """
        name = getattr(config, 'name', None) or server_name
        state = await self._recover(server_name, session)
        if state == 'closed':
            return f"Error: '{name}' was disconnected while running '{tool_name}'."
        if state == 'dropped':
            # Remote servers reconnect on the next call (registry.prepare).
            return f"Error: lost the connection to '{name}' while running '{tool_name}'. Try again."
        if state == 'stopped':
            return (f"Error: '{name}' stopped while running '{tool_name}', and it is set not to start again. "
                    "The person can start it with Test under Settings > Connections.")
        if state in ('restarted', 'replaced'):
            return (f"Error: '{name}' stopped while running '{tool_name}'. It was started again; "
                    "check whether the action happened before trying again.")
        return f"Error: '{name}' stopped while running '{tool_name}' and could not be started again."

    async def list_resources(self, server_name: str) -> list[dict[str, Any]] | None:
        """List resources available on a specific server"""
        if server_name not in self.sessions:
            logger.error(f"Not connected to server: {server_name}")
            return None

        try:
            session = self.sessions[server_name]
            response = await session.list_resources()
            return [resource.model_dump() for resource in response.resources]
        except Exception as e:
            logger.error(f"Error listing resources for server {server_name}: {e}")
            return None

    async def read_resource(self, server_name: str, uri: str) -> Any | None:
        """Read one resource (such as a tool's ``ui://`` screen). None on failure."""
        if server_name not in self.sessions:
            logger.error(f"Not connected to server: {server_name}")
            return None
        try:
            return await asyncio.wait_for(
                self.sessions[server_name].read_resource(uri), timeout=DEFAULT_MCP_TIMEOUT
            )
        except Exception as e:
            logger.error(f"Error reading resource {uri} on server {server_name}: {e}")
            return None

    async def test_connection(self, server_config: MCPServerConfig) -> dict[str, Any]:
        """Test connection to a server without maintaining the connection"""
        temp_client = DynamicMCPClient()
        try:
            success = await temp_client.connect_to_server(server_config)
            if success:
                # Try to list tools to verify the connection works
                tools = await temp_client.list_tools(server_config.name)
                tool_count = len(tools) if tools else 0

                await temp_client.disconnect_from_server(server_config.name)

                return {
                    "success": True,
                    "message": f"Successfully connected to {server_config.name}",
                    "tool_count": tool_count,
                    "transport": server_config.transport.value
                }
            else:
                return {
                    "success": False,
                    "error": "Failed to connect to server"
                }
        except Exception as e:
            return {
                "success": False,
                "error": str(e)
            }
        finally:
            await temp_client.disconnect_all()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.disconnect_all()

class ToolContent(list):
    """A tool's content blocks, as callers always got them, carrying the
    whole result (``structured_content``, ``meta``) for a screen to show."""

    result: Any = None


# Global dynamic client instance
_dynamic_client = None
_cleanup_registered = False


async def get_dynamic_client():
    """Get or create the global dynamic client"""
    global _dynamic_client, _cleanup_registered
    if _dynamic_client is None:
        _dynamic_client = DynamicMCPClient()
        if not _cleanup_registered:
            import atexit
            atexit.register(_shutdown_dynamic_client_atexit)
            _cleanup_registered = True
    return _dynamic_client


def _shutdown_dynamic_client_atexit():
    """Best-effort teardown of MCP stdio subprocesses at interpreter exit so
    they aren't orphaned. ponytail: sessions were opened on the app loop; if
    it's already closed, aclose() may fail — swallow and rely on OS child
    reaping as the backstop. Timeout-bounded so a hung server can't wedge exit."""
    client = _dynamic_client
    if client is None or not getattr(client, 'exit_stacks', None):
        return
    try:
        asyncio.get_running_loop()
        return  # a loop is still running; skip (avoid nested-run errors)
    except RuntimeError:
        pass
    try:
        asyncio.run(asyncio.wait_for(client.disconnect_all(), timeout=5))
    except Exception as e:
        logger.debug(f"MCP atexit cleanup incomplete: {e}")
