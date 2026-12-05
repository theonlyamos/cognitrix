import asyncio
import logging
import signal
import socket

import httpx
import pytest

from cognitrix.computer.paired import relay


async def test_relay_preserves_main_server_state_and_drains(monkeypatch, unused_tcp_port, caplog):
    monkeypatch.setenv('COGNITRIX_RELAY_PORT', str(unused_tcp_port))
    term_handler = signal.getsignal(signal.SIGTERM)
    access_logger = logging.getLogger('uvicorn.access')
    caplog.set_level(logging.INFO, logger=access_logger.name)
    received = asyncio.Event()
    finish_request = asyncio.Event()

    async def app(scope, receive, send):
        received.set()
        await finish_request.wait()
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'done'})

    async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{unused_tcp_port}') as client:
        async with relay.relay_listener(app):
            assert signal.getsignal(signal.SIGTERM) == term_handler
            assert access_logger.level == logging.INFO
            request = asyncio.create_task(client.post(relay.PATH))
            await asyncio.wait_for(received.wait(), timeout=3)
            asyncio.get_running_loop().call_later(0.3, finish_request.set)

        assert finish_request.is_set()
        assert (await request).text == 'done'
        with pytest.raises(httpx.ConnectError):
            await client.post(relay.PATH)


async def test_occupied_relay_port_fails_app_startup(monkeypatch):
    with socket.socket() as occupied:
        occupied.bind(('127.0.0.1', 0))
        occupied.listen()
        monkeypatch.setenv('COGNITRIX_RELAY_PORT', str(occupied.getsockname()[1]))
        with pytest.raises(OSError):
            async with relay.relay_listener(None):
                pytest.fail('The relay port is already in use')
