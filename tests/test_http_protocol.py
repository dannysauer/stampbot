"""Tests for the limits on what one connection may send."""

from __future__ import annotations

import asyncio
import contextlib
import runpy
from unittest.mock import Mock, patch

import pytest
import pytest_asyncio
import uvicorn
from uvicorn.server import ServerState

from stampbot.http_protocol import (
    MAX_PIPELINED_REQUESTS,
    MAX_REQUEST_HEAD_SIZE,
    LimitedHttpProtocol,
)

GET = b"GET /get HTTP/1.1\r\nHost: localhost\r\n"
POST = b"POST /post HTTP/1.1\r\nHost: localhost\r\n"
CHUNKED = POST + b"Transfer-Encoding: chunked\r\n\r\n1\r\na\r\n"
CONNECT = b"CONNECT http://localhost/get HTTP/1.1\r\nHost: localhost\r\n\r\n"
HIDDEN = b"GET /hidden HTTP/1.1\r\nHost: localhost\r\n\r\n"
HIDDEN_LENGTH = b"Content-Length: %d\r\n" % len(HIDDEN)
H2C = b"Connection: Upgrade\r\nUpgrade: h2c\r\n\r\n"
WEBSOCKET = (
    b"Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
    b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
)


async def _count_body(scope, receive, send):
    """Answer with the size of the request body, and any X-Trailer header."""
    if scope["type"] == "websocket":
        await send({"type": "websocket.close"})
        return
    size = 0
    more = True
    while more:
        message = await receive()
        size += len(message.get("body", b""))
        more = message.get("more_body", False)
    body = str(size).encode() + dict(scope["headers"]).get(b"x-trailer", b"")
    headers = [(b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": body})


@pytest_asyncio.fixture
async def connection():
    """Connect to a server with the protocol, and list the paths it serves."""
    paths = []

    async def app(scope, receive, send):
        paths.append(scope["path"])
        await _count_body(scope, receive, send)

    # Longer than the limits below, so a connection left open by mistake fails the test.
    config = uvicorn.Config(app, lifespan="off", log_config=None, timeout_keep_alive=30)
    listener = await asyncio.get_running_loop().create_server(
        lambda: LimitedHttpProtocol(config, ServerState(), {}), "127.0.0.1", 0
    )
    async with listener:
        port = listener.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        yield reader, writer, paths
        writer.close()


async def _answer(reader: asyncio.StreamReader) -> bytes:
    """Read one response and return its status and body."""
    async with asyncio.timeout(5):
        head = await reader.readuntil(b"\r\n\r\n")
        size = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
        return head.split()[1] + b" " + await reader.readexactly(size)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start",
    [b"GET /", POST + b"X-Padding: ", CHUNKED + b"1;padding=", CHUNKED + b"0\r\nX-Trailer: "],
    ids=["request line", "header", "chunk extension", "trailer"],
)
async def test_endless_headers_are_refused(connection, start):
    """Test nothing that comes before or after the body can grow without limit."""
    reader, writer, _ = connection
    writer.write(start + b"a" * (MAX_REQUEST_HEAD_SIZE - len(start)))
    await writer.drain()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(reader.read(1), 0.2)

    writer.write(b"a" * (MAX_REQUEST_HEAD_SIZE + 1))

    assert await _answer(reader) == b"400 Request headers are too large."
    assert await reader.read() == b""  # The server closed the connection.


@pytest.mark.asyncio
async def test_the_limit_ignores_bodies_and_starts_over_for_each_request(connection):
    """Test a long-lived connection can carry any number of ordinary requests."""
    reader, writer, _ = connection
    padding = b"X-Padding: " + b"a" * (MAX_REQUEST_HEAD_SIZE // 2) + b"\r\n"

    for size in (0, 900_000, 0, 40_000):
        writer.write(POST + padding + b"Content-Length: %d\r\n\r\n" % size + b"b" * size)
        assert await _answer(reader) == b"200 %d" % size

    writer.write(CHUNKED + b"1\r\nb\r\n" * 20_000 + b"0\r\n\r\n")
    assert await _answer(reader) == b"200 20001"


@pytest.mark.asyncio
async def test_requests_sent_ahead_are_answered_up_to_a_limit(connection):
    """Test one connection can't queue requests without limit."""
    reader, writer, _ = connection
    request = POST + b"Content-Length: 0\r\n\r\n"
    # The first request is in progress, so it isn't waiting.
    writer.write(request * (MAX_PIPELINED_REQUESTS + 1))
    for _ in range(MAX_PIPELINED_REQUESTS + 1):
        assert await _answer(reader) == b"200 0"

    writer.write(request * (MAX_PIPELINED_REQUESTS + 2))
    assert await _answer(reader) == b"400 Invalid HTTP request received."
    assert await reader.read() == b""


@pytest.mark.asyncio
async def test_a_trailer_is_not_a_header(connection):
    """Test a field after the body can't stand in for one that must come before it."""
    reader, writer, _ = connection
    writer.write(CHUNKED + b"0\r\nX-Trailer: late\r\n\r\n")
    assert await _answer(reader) == b"200 1"

    writer.write(POST + b"X-Trailer: early\r\nContent-Length: 0\r\n\r\n")
    assert await _answer(reader) == b"200 0early"


@pytest.mark.asyncio
async def test_a_malformed_request_gets_one_answer(connection, caplog):
    """Test an oversize read that isn't HTTP is refused once, by the parser."""
    reader, writer, _ = connection
    writer.write(b"\x00" * (MAX_REQUEST_HEAD_SIZE + 1))

    assert await _answer(reader) == b"400 Invalid HTTP request received."
    assert await reader.read() == b""
    assert caplog.messages == ["Invalid HTTP request received."]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("offer", "status"),
    [(POST + HIDDEN_LENGTH + H2C, b"200"), (GET + WEBSOCKET, b"403"), (CONNECT, b"200")],
    ids=["h2c", "websocket", "connect"],
)
async def test_later_bytes_never_run_as_a_request(connection, offer, status):
    """Test nothing is served on a connection after an upgrade offer."""
    reader, writer, paths = connection
    async with asyncio.timeout(5):
        writer.write(offer)
        answer = await reader.readuntil(b"\r\n\r\n")
        writer.write(HIDDEN)
        # The server may reset the connection, because it doesn't read this.
        with contextlib.suppress(ConnectionError):
            await reader.read()
    assert "/hidden" not in paths
    assert answer.startswith(b"HTTP/1.1 " + status)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "later",
    [GET + WEBSOCKET, b"{}", b"a" * (MAX_REQUEST_HEAD_SIZE + 1)],
    ids=["websocket", "not HTTP", "over the header limit"],
)
async def test_what_arrives_before_the_answer_is_ignored(later):
    """Test later bytes can't change the answer, which says the connection closes."""
    state = ServerState()
    protocol = LimitedHttpProtocol(uvicorn.Config(_count_body, log_config=None), state, {})
    transport = Mock(**{"get_extra_info.return_value": None, "is_closing.return_value": False})
    protocol.connection_made(transport)
    protocol.data_received(GET + H2C)
    protocol.data_received(later)  # The app can't start until this test awaits.
    await asyncio.gather(*state.tasks)
    answer = b"".join(call.args[0] for call in transport.write.call_args_list)
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert b"\r\nconnection: close\r\n" in answer
    transport.set_protocol.assert_not_called()
    transport.close.assert_called_once()


@pytest.mark.asyncio
async def test_a_body_that_looks_like_a_request_is_only_a_body(connection):
    """Test a body isn't served, and the connection stays open, without an upgrade offer."""
    reader, writer, paths = connection
    for _ in range(2):
        writer.write(POST + HIDDEN_LENGTH + b"\r\n" + HIDDEN)
        assert await _answer(reader) == b"200 %d" % len(HIDDEN)
    assert paths == ["/post", "/post"]


def test_the_server_uses_the_protocol():
    """Test ``python -m stampbot`` doesn't fall back to Uvicorn's own protocol."""
    with patch("uvicorn.run") as run:
        runpy.run_module("stampbot", run_name="__main__")
    assert run.call_args.kwargs["http"] is LimitedHttpProtocol
