"""Tests that run the real server process."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time

import pytest


@pytest.fixture
def server(tmp_path):
    """Run ``python -m stampbot`` and yield its port and a function that stops it."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = {
        **os.environ,
        "STAMPBOT_HOST": "127.0.0.1",
        "STAMPBOT_PORT": str(port),
        "STAMPBOT_LOG_FORMAT": "json",
    }
    log = tmp_path / "server.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "stampbot"], env=environment, stdout=output, stderr=output
        )
        deadline = time.monotonic() + 20
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, log.read_text()
                time.sleep(0.05)

        def stop() -> str:
            process.terminate()
            process.wait(10)
            return log.read_text()

        try:
            yield port, stop
        finally:
            process.kill()
            process.wait(10)


def _exchange(port: int, request: bytes) -> bytes:
    """Send raw bytes and return whatever the server answers before it closes."""
    with socket.create_connection(("127.0.0.1", port), 5) as connection:
        connection.settimeout(5)
        try:
            connection.sendall(request)
            return connection.recv(1024)
        except ConnectionError:
            return b""


def test_server_limits_headers_and_logs_every_line_as_json(server):
    """Test the server refuses endless headers and formats uvicorn's own records."""
    port, stop = server
    head = b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"

    # GitHub's headers fit well inside the limit. Twice the limit doesn't, and
    # the request never ends, so only the limit can produce an answer.
    allowed = _exchange(port, head + b"X-Padding: " + b"a" * 8192 + b"\r\n\r\n")
    refused = _exchange(port, head + b"X-Padding: " + b"a" * 32768)

    assert allowed.startswith(b"HTTP/1.1 200")
    assert refused.startswith(b"HTTP/1.1 400")

    records = [json.loads(line) for line in stop().splitlines()]
    loggers = {record["logger"] for record in records}
    assert {"stampbot.main", "uvicorn.error", "uvicorn.access"} <= loggers
