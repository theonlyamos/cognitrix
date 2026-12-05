"""
User interface components and initialization.
"""
import logging
import sys

logger = logging.getLogger('cognitrix.log')


async def dispatch_verified_websocket(manager, websocket, token, verify_token):
    """Resolve one JWT user and pass only its stable principal to the manager."""
    if token:
        user = await verify_token(token)
        if user is not None:
            from cognitrix.session_ownership import principal_key

            try:
                user_key = principal_key(user)
            except ValueError:
                user_key = None
            if user_key is not None:
                await manager.websocket_endpoint(websocket, user_key)
                return
    await websocket.close(code=4003, reason='Unauthorized')


async def start_web_ui(agent, first_run: bool = False):
    """Initialize and start the web UI.

    first_run: no provider key yet; once the server is listening, say where
    to finish setting up.
    """
    import uvicorn
    from dotenv import load_dotenv
    from fastapi import Query, WebSocket

    from cognitrix.utils.sse import SSEManager
    from cognitrix.utils.ws import WebSocketManager

    from ..api.main import app
    from ..common.security import verify_token

    load_dotenv()

    # agent is None on a first run with no provider key: the web app's first
    # sign-in sets up the assistant (api/routes/onboarding.py), and the app
    # then runs as the desktop engine does (cognitrix/desktop.py), without the
    # CLI agent's legacy /ws and session stream.
    if agent is not None:
        ws_manager = WebSocketManager(agent)
        sse_manager = SSEManager(agent)

        @app.middleware("http")
        async def add_middleware_data(request, call_next):
            request.state.agent = agent
            request.state.sse_manager = sse_manager
            response = await call_next(request)
            return response

        @app.websocket("/ws")
        async def websocket_endpoint(websocket: 'WebSocket', token: str = Query(None)):
            await dispatch_verified_websocket(
                ws_manager,
                websocket,
                token,
                verify_token,
            )

    # Start the web server
    # Settings > Tailscale > Only reachable through Tailscale: the Tailscale
    # doors (cognitrix/tailscale/doors.py) are then the only way in from outside.
    from cognitrix.app_settings import get_bool
    host = "127.0.0.1" if get_bool('COGNITRIX_LISTEN_LOCAL', False) else "0.0.0.0"  # noqa: S104
    config = uvicorn.Config(app, host=host, port=8000, log_level="info")
    server = uvicorn.Server(config)
    # A separate worker (Docker Compose) reaches this process on a relay-only port, which keeps
    # working when the app itself listens on loopback only (cognitrix/computer/paired/relay.py).
    from cognitrix.computer.paired.relay import only_relay, relay_port
    if relay_port() is not None:
        import asyncio as _asyncio
        relay_server = uvicorn.Server(uvicorn.Config(
            only_relay(app), host="0.0.0.0", port=relay_port(), log_level="warning", lifespan="off"))  # noqa: S104
        relay_task = _asyncio.ensure_future(relay_server.serve())
        relay_task.add_done_callback(lambda t: t.cancelled() or t.exception())
    if not first_run:
        await server.serve()
        return
    import asyncio
    serving = asyncio.create_task(server.serve())
    while not server.started and not serving.done():
        await asyncio.sleep(0.1)
    if server.started:
        print(f"Open http://localhost:{config.port} to create your account and set up your assistant.",
              file=sys.stderr, flush=True)
    await serving


async def prompt_agent(assistant, prompt):
    """Send a prompt to the agent and get response."""
    from cognitrix.sessions.base import Session
    from cognitrix.tools.utils import trusted_local_execution_context
    session = await Session.get_by_agent_id(assistant.id)
    if not session:
        session = Session(agent_id=assistant.id)
    await session(
        prompt,
        assistant,
        tool_context=trusted_local_execution_context(),
    )
    return session
