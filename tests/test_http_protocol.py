"""Tests for closing the connection after an upgrade offer."""

from __future__ import annotations

import asyncio
import contextlib
import runpy
from unittest.mock import Mock, patch

import pytest
import pytest_asyncio
import uvicorn
from uvicorn.server import ServerState

from stampbot.http_protocol import CloseAfterUpgradeProtocol

HIDDEN = b"GET /hidden HTTP/1.1\r\nHost: localhost\r\n\r\n"
POST = b"POST /post HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n" % len(HIDDEN)
GET = b"GET /get HTTP/1.1\r\nHost: localhost\r\n"
CONNECT = b"CONNECT http://localhost/get HTTP/1.1\r\nHost: localhost\r\n\r\n"
OFFERS = {
    "h2c": b"Connection: Upgrade\r\nUpgrade: h2c\r\n\r\n",
    "websocket": b"Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
    b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n",
}


@pytest_asyncio.fixture
async def server():
    """Run a server with the protocol, and yield its port and the paths it served."""
    paths = []

    async def app(scope, receive, send):
        paths.append(scope["path"])
        if scope["type"] == "websocket":
            await send({"type": "websocket.close"})
            return
        headers = [(b"content-length", b"0")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body"})

    # Shorter than the limit in _send, so an open connection fails on what was served.
    config = uvicorn.Config(app, lifespan="off", log_config=None, timeout_keep_alive=1)
    listener = await asyncio.get_running_loop().create_server(
        lambda: CloseAfterUpgradeProtocol(config, ServerState(), {}), "127.0.0.1", 0
    )
    async with listener:
        yield listener.sockets[0].getsockname()[1], paths


async def _send(port: int, *writes: bytes) -> bytes:
    """Send each write once the one before was answered, and return all answers."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    answers = b""
    # The server may close, or reset the connection, before it has read everything.
    with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
        async with asyncio.timeout(5):
            for data in writes:
                writer.write(data)
                answers += await reader.readuntil(b"\r\n\r\n")
            answers += await reader.read()
    writer.close()
    return answers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_", "status"),
    [(POST + OFFERS["h2c"], b"200"), (GET + OFFERS["websocket"], b"403"), (CONNECT, b"200")],
    ids=["h2c", "websocket", "connect"],
)
async def test_later_bytes_never_run_as_a_request(server, request_, status):
    """Test nothing is served on a connection after an upgrade offer."""
    port, paths = server
    answers = await _send(port, request_, HIDDEN)
    assert "/hidden" not in paths
    assert answers.startswith(b"HTTP/1.1 " + status)


@pytest.mark.asyncio
@pytest.mark.parametrize("later", [GET + OFFERS["websocket"], b"{}"], ids=["websocket", "not HTTP"])
async def test_what_arrives_before_the_answer_is_ignored(later):
    """Test later bytes can't change the answer, which says the connection closes."""

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body"})

    state = ServerState()
    protocol = CloseAfterUpgradeProtocol(uvicorn.Config(app, log_config=None), state, {})
    transport = Mock(**{"get_extra_info.return_value": None, "is_closing.return_value": False})
    protocol.connection_made(transport)
    protocol.data_received(GET + OFFERS["h2c"])
    protocol.data_received(later)  # The app can't start until this test awaits.
    await asyncio.gather(*state.tasks)
    answer = b"".join(call.args[0] for call in transport.write.call_args_list)
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert b"\r\nconnection: close\r\n" in answer
    transport.set_protocol.assert_not_called()
    transport.close.assert_called_once()


@pytest.mark.asyncio
async def test_other_requests_share_a_connection(server):
    """Test a body that looks like a request is only a body without an upgrade offer."""
    port, paths = server
    ending = b"Connection: close\r\n\r\n"
    await _send(port, POST + b"\r\n" + HIDDEN, POST + b"\r\n" + HIDDEN, GET + ending)
    assert paths == ["/post", "/post", "/get"]


def test_the_server_uses_the_protocol():
    """Test ``python -m stampbot`` doesn't fall back to Uvicorn's own protocol."""
    with patch("uvicorn.run") as run:
        runpy.run_module("stampbot", run_name="__main__")
    assert run.call_args.kwargs["http"] is CloseAfterUpgradeProtocol
