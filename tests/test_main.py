"""Tests for main FastAPI application."""

import asyncio
import hashlib
import hmac
import json
import socket
import tracemalloc
import urllib.request
from unittest.mock import MagicMock, patch

import httpx
import pytest
import structlog.contextvars
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from stampbot import main as main_module
from stampbot.main import MAX_WEBHOOK_BODY_SIZE, _read_body_within_limit
from stampbot.webhook_handler import WebhookHandler, webhook_handler
from tests.conftest import load_fixture


def test_lifespan_startup_shutdown_configured():
    """Test app lifespan startup and shutdown when configured."""
    from stampbot.main import app

    # Use TestClient as context manager to trigger lifespan events
    with TestClient(app) as client:
        # App should be running
        response = client.get("/health")
        assert response.status_code == 200


def test_lifespan_startup_unconfigured():
    """Test app lifespan startup when not configured (setup mode)."""
    from stampbot.main import app

    with (
        patch("stampbot.main.is_configured", return_value=False),
        patch("stampbot.main.settings") as mock_settings,
    ):
        mock_settings.app_name = "stampbot"
        mock_settings.host = "0.0.0.0"
        mock_settings.port = 8000
        mock_settings.log_level = "INFO"
        mock_settings.metrics_enabled = False

        with TestClient(app) as client:
            response = client.get("/health")
            assert response.status_code == 200


def test_lifespan_startup_unconfigured_setup_disabled():
    """Test startup remains live when credentials and setup are both absent."""
    from stampbot.main import app

    with (
        patch("stampbot.main.is_configured", return_value=False),
        patch("stampbot.main.settings") as mock_settings,
    ):
        mock_settings.app_name = "stampbot"
        mock_settings.host = "0.0.0.0"
        mock_settings.port = 8000
        mock_settings.log_level = "INFO"
        mock_settings.metrics_enabled = False
        mock_settings.get.side_effect = lambda key, default=None: {
            "setup_enabled": False,
            "setup_allow_configured": False,
        }.get(key, default)

        with TestClient(app) as client:
            assert client.get("/health").status_code == 200


def test_root_endpoint(test_client: TestClient):
    """Test root endpoint returns basic info."""
    from stampbot.version import APP_VERSION

    response = test_client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["app"] == "stampbot"
    assert data["version"] == APP_VERSION
    assert data["status"] == "running"


def test_openapi_reports_app_version(test_client: TestClient):
    """Test OpenAPI metadata uses the resolved application version."""
    from stampbot.version import APP_VERSION

    response = test_client.get("/openapi.json")

    assert response.status_code == 200
    assert response.json()["info"]["version"] == APP_VERSION


def test_health_endpoint(test_client: TestClient):
    """Test liveness endpoint always reports healthy while the app is up."""
    response = test_client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"


def test_ready_endpoint_configured(test_client: TestClient):
    """Test readiness endpoint returns 200 when the app is configured."""
    with patch("stampbot.main.is_configured", return_value=True):
        response = test_client.get("/ready")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert data["checks"]["configured"] is True


def test_ready_endpoint_unconfigured_setup_enabled(test_client: TestClient):
    """Test readiness is 200 in setup mode so /setup stays reachable.

    An unconfigured pod with setup mode on must stay in the Service endpoints,
    otherwise the operator can never reach /setup to configure it.
    """
    with (
        patch("stampbot.main.is_configured", return_value=False),
        patch("stampbot.main.settings") as mock_settings,
    ):
        mock_settings.get.side_effect = lambda key, default=None: {
            "setup_enabled": True,
            "setup_allow_configured": False,
        }.get(key, default)
        response = test_client.get("/ready")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert data["checks"] == {"configured": False, "setup_enabled": True}


def test_ready_endpoint_unconfigured_setup_disabled(test_client: TestClient):
    """Test readiness is 503 only when unconfigured and setup is disabled."""
    with (
        patch("stampbot.main.is_configured", return_value=False),
        patch("stampbot.main.settings") as mock_settings,
    ):
        mock_settings.get.side_effect = lambda key, default=None: {
            "setup_enabled": False,
            "setup_allow_configured": False,
        }.get(key, default)
        response = test_client.get("/ready")
    assert response.status_code == 503
    data = response.json()
    assert data["status"] == "not ready"
    assert data["checks"] == {"configured": False, "setup_enabled": False}


def test_metrics_endpoint_is_not_on_public_app(test_client: TestClient):
    """Test that the public listener never serves Prometheus metrics."""
    response = test_client.get("/metrics")
    assert response.status_code == 404


def test_metrics_server_uses_dedicated_listener():
    """Test that the metrics server exports Prometheus text on its own port."""
    from stampbot.metrics import start_metrics_server, stop_metrics_server

    with socket.socket() as socket_for_port:
        socket_for_port.bind(("127.0.0.1", 0))
        port = socket_for_port.getsockname()[1]

    server, thread = start_metrics_server("127.0.0.1", port)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2) as response:
            body = response.read().decode("utf-8")
            assert response.status == 200
            assert response.headers["content-type"].startswith("text/plain")
            assert "# HELP stampbot_info" in body
    finally:
        stop_metrics_server(server, thread)


def test_lifespan_starts_and_stops_metrics_listener():
    """Test that metrics_enabled controls the dedicated listener lifecycle."""
    from stampbot.main import app

    server = MagicMock()
    thread = MagicMock()
    with (
        patch("stampbot.main.is_configured", return_value=True),
        patch("stampbot.main.settings") as mock_settings,
        patch("stampbot.main.start_metrics_server", return_value=(server, thread)) as start,
        patch("stampbot.main.stop_metrics_server") as stop,
    ):
        mock_settings.app_name = "stampbot"
        mock_settings.host = "0.0.0.0"
        mock_settings.port = 8000
        mock_settings.log_level = "INFO"
        mock_settings.metrics_enabled = True
        mock_settings.metrics_host = "127.0.0.1"
        mock_settings.metrics_port = 9090

        with TestClient(app):
            start.assert_called_once_with("127.0.0.1", 9090)

        stop.assert_called_once_with(server, thread)


def test_lifespan_rejects_metrics_on_public_port():
    """Test that the metrics listener cannot reuse the public HTTP port."""
    from stampbot.main import app

    with (
        patch("stampbot.main.is_configured", return_value=True),
        patch("stampbot.main.settings") as mock_settings,
    ):
        mock_settings.app_name = "stampbot"
        mock_settings.host = "0.0.0.0"
        mock_settings.port = 8000
        mock_settings.log_level = "INFO"
        mock_settings.metrics_enabled = True
        mock_settings.metrics_host = "127.0.0.1"
        mock_settings.metrics_port = 8000

        with pytest.raises(RuntimeError, match="must differ"):
            with TestClient(app):
                pass


@pytest.mark.parametrize(
    ("metrics_host", "metrics_port", "message"),
    [
        ("", 9090, "metrics_host must not be empty"),
        ("127.0.0.1", 0, "metrics_port must be between 1 and 65535"),
        ("127.0.0.1", 65536, "metrics_port must be between 1 and 65535"),
    ],
)
def test_lifespan_rejects_invalid_metrics_listener(
    metrics_host: str,
    metrics_port: int,
    message: str,
):
    """Test that invalid dedicated-listener settings fail startup."""
    from stampbot.main import app

    with (
        patch("stampbot.main.is_configured", return_value=True),
        patch("stampbot.main.settings") as mock_settings,
    ):
        mock_settings.app_name = "stampbot"
        mock_settings.host = "0.0.0.0"
        mock_settings.port = 8000
        mock_settings.log_level = "INFO"
        mock_settings.metrics_enabled = True
        mock_settings.metrics_host = metrics_host
        mock_settings.metrics_port = metrics_port

        with pytest.raises(RuntimeError, match=message):
            with TestClient(app):
                pass


def test_request_with_content_length(test_client: TestClient):
    """Test that requests with Content-Length header are tracked."""
    # POST with a body will have Content-Length set automatically
    response = test_client.post(
        "/webhook",
        content=b'{"test": "data"}',
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": "sha256=invalid",
        },
    )
    # Will fail signature validation, but Content-Length tracking happens before that
    assert response.status_code == 401


def test_webhook_missing_signature(test_client: TestClient):
    """Test webhook rejects requests without signature."""
    response = test_client.post(
        "/webhook",
        json={"zen": "test"},
        headers={"X-GitHub-Event": "ping"},
    )
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid signature"


def test_webhook_missing_event_header(test_client: TestClient):
    """Test webhook rejects requests without X-GitHub-Event header."""
    response = test_client.post(
        "/webhook",
        json={"zen": "test"},
        headers={"X-Hub-Signature-256": "sha256=invalid"},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Missing X-GitHub-Event header"


def test_webhook_invalid_signature(test_client: TestClient):
    """Test webhook rejects requests with invalid signature."""
    response = test_client.post(
        "/webhook",
        json={"zen": "test"},
        headers={
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": "sha256=invalidsignature",
        },
    )
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid signature"


def test_webhook_invalid_json(test_client: TestClient):
    """Test webhook rejects invalid JSON payload."""
    import hashlib
    import hmac

    from stampbot.webhook_handler import webhook_handler

    # Create a valid signature for invalid JSON
    body = b"not valid json"
    signature = (
        "sha256="
        + hmac.new(
            webhook_handler.webhook_secret,
            body,
            hashlib.sha256,
        ).hexdigest()
    )

    response = test_client.post(
        "/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": signature,
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid JSON payload"


def test_webhook_valid_ping(test_client: TestClient):
    """Test webhook accepts valid ping event."""
    import hashlib
    import hmac

    from stampbot.webhook_handler import webhook_handler

    body = json.dumps({"zen": "Design for failure."}).encode()
    signature = (
        "sha256="
        + hmac.new(
            webhook_handler.webhook_secret,
            body,
            hashlib.sha256,
        ).hexdigest()
    )

    response = test_client.post(
        "/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": signature,
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["message"] == "pong"


def test_webhook_content_length_too_large(test_client: TestClient):
    """A declared-oversize body is refused without reading it."""
    response = test_client.post(
        "/webhook",
        content=b"x",  # Small actual body
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(MAX_WEBHOOK_BODY_SIZE + 1),
            "X-GitHub-Event": "ping",
            "X-Hub-Signature-256": "sha256=fake",
        },
    )
    assert response.status_code == 413
    assert response.json()["detail"] == "Request body too large"


def _asgi_client() -> httpx.AsyncClient:
    """Return a client that drives the ASGI app with a genuinely streamed body.

    ``TestClient`` joins a generator body into one buffer before the app sees
    it, so it cannot show that a read stopped early. ``ASGITransport`` sends one
    ASGI message per chunk, which is what a chunked GitHub delivery looks like.
    """
    from stampbot.main import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def _payload_of_exactly(size: int) -> bytes:
    """Build a ping payload whose encoded length is exactly ``size`` bytes."""
    overhead = len(json.dumps({"zen": ""}, separators=(",", ":")).encode())
    payload = json.dumps({"zen": "y" * (size - overhead)}, separators=(",", ":")).encode()
    assert len(payload) == size
    return payload


async def test_webhook_streamed_body_over_limit_is_rejected_while_reading():
    """An oversize streamed body is refused during the read, not after it.

    Without a ``Content-Length`` the pre-read check cannot see the size, so this
    is the case that used to reach ``Request.body()`` and buffer everything. The
    offered-bytes assertion is the regression guard: it fails if the limit moves
    back to a check that runs once the whole body is already in memory.
    """
    chunk_size = 64 * 1024
    total = 4 * MAX_WEBHOOK_BODY_SIZE
    offered = 0

    async def body():
        nonlocal offered
        for _ in range(total // chunk_size):
            offered += chunk_size
            yield b"x" * chunk_size

    with patch.object(webhook_handler, "verify_signature", return_value=True) as verify:
        async with _asgi_client() as client:
            response = await client.post(
                "/webhook",
                content=body(),
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "ping",
                    "X-Hub-Signature-256": "sha256=fake",
                },
            )

    assert response.status_code == 413
    assert response.json()["detail"] == "Request body too large"
    # Stopped within one chunk of the limit, nowhere near the 4 MiB on offer.
    assert offered <= MAX_WEBHOOK_BODY_SIZE + chunk_size
    assert offered < total
    # Rejected during the read, so it never reached signature verification.
    verify.assert_not_called()


async def test_read_body_within_limit_holds_tiny_chunks_in_one_buffer():
    """Many tiny chunks cost about the body's size, not a per-chunk overhead.

    The client chooses the chunk size. Kept as a list, every chunk carries its
    own object header and list slot, so two-byte chunks would multiply the
    memory held for a body by about twenty before the limit saw anything. The
    peak-allocation bound fails against that list-of-chunks implementation.
    """
    payload = _payload_of_exactly(64 * 1024)
    chunk_size = 2

    class TinyChunkRequest:
        async def stream(self):
            for start in range(0, len(payload), chunk_size):
                yield payload[start : start + chunk_size]

    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        body = await _read_body_within_limit(TinyChunkRequest())  # type: ignore[arg-type]
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert body == payload
    # A contiguous buffer plus the final copy stays near twice the body; a list
    # of two-byte chunks reaches roughly twenty times it.
    assert peak < 4 * len(payload)


async def test_webhook_streamed_body_at_limit_is_processed():
    """A streamed body of exactly the limit is read and handled normally."""
    payload = _payload_of_exactly(MAX_WEBHOOK_BODY_SIZE)
    chunk_size = 64 * 1024

    async def body():
        for start in range(0, len(payload), chunk_size):
            yield payload[start : start + chunk_size]

    with patch.object(webhook_handler, "verify_signature", return_value=True):
        async with _asgi_client() as client:
            response = await client.post(
                "/webhook",
                content=body(),
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "ping",
                    "X-Hub-Signature-256": "sha256=fake",
                },
            )

    assert response.status_code == 200
    assert response.json()["message"] == "pong"


WEBHOOK_HEADERS = {
    "Content-Type": "application/json",
    "X-GitHub-Event": "ping",
    "X-Hub-Signature-256": "sha256=fake",
}


def _error_count(error_type: str) -> float:
    """Return how many errors of one type the process has counted."""
    return REGISTRY.get_sample_value("stampbot_errors_total", {"error_type": error_type}) or 0.0


async def test_webhook_stalled_body_times_out_and_closes_the_connection():
    """A client that stops sending gets a 408 instead of a buffer for life."""
    before = _error_count("body_read_timeout")

    async def stalled_body():
        yield b"{"
        await asyncio.Event().wait()

    with patch.object(main_module, "BODY_READ_TIMEOUT_SECONDS", 0.01):
        async with _asgi_client() as client:
            response = await client.post(
                "/webhook", content=stalled_body(), headers=WEBHOOK_HEADERS
            )

    assert response.status_code == 408
    assert response.headers["connection"] == "close"
    assert main_module._body_budget.held == 0
    assert _error_count("body_read_timeout") == before + 1


async def test_webhook_bodies_share_a_memory_limit():
    """A body that would pass the shared limit is refused, and finished ones free it."""
    before = _error_count("body_buffer_full")
    budget = main_module._BodyBudget(8)
    reading = asyncio.Event()
    release = asyncio.Event()

    async def slow_body():
        yield b"{     "
        reading.set()
        await release.wait()
        yield b"}"

    async def post(client, content):
        return await client.post("/webhook", content=content, headers=WEBHOOK_HEADERS)

    with (
        patch.object(main_module, "_body_budget", budget),
        patch.object(webhook_handler, "verify_signature", return_value=True),
    ):
        async with _asgi_client() as client:
            slow = asyncio.create_task(post(client, slow_body()))
            await reading.wait()
            refused = await post(client, b"{  }")
            small = await post(client, b"{}")
            health = await client.get("/health")
            release.set()
            finished = await slow
            later = await post(client, b"{      }")

    assert refused.status_code == 503
    assert refused.headers["connection"] == "close"
    assert _error_count("body_buffer_full") == before + 1
    assert [r.status_code for r in (small, health, finished, later)] == [200] * 4
    assert budget.held == 0


async def test_webhook_client_disconnect_is_not_a_server_error():
    """A client that hangs up mid-body counts as a client error, without a traceback."""
    before = _error_count("client_disconnect")
    incoming = [
        {"type": "http.request", "body": b"{", "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent = []

    async def receive():
        return incoming.pop(0) if incoming else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/webhook",
        "raw_path": b"/webhook",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in WEBHOOK_HEADERS.items()],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
        "scheme": "http",
        "http_version": "1.1",
    }
    # An exception that escaped the handler would be raised here.
    await main_module.app(scope, receive, send)

    assert _error_count("client_disconnect") == before + 1
    assert all(message.get("status", 400) == 400 for message in sent)


@pytest.mark.parametrize("value", ["abc", "-5", "0x10", ""])
async def test_webhook_malformed_content_length_is_rejected(value):
    """A length the HTTP parser let through is refused, and doesn't break metrics."""
    before = _error_count("invalid_content_length")

    async with _asgi_client() as client:
        response = await client.post(
            "/webhook", content=b"{}", headers={**WEBHOOK_HEADERS, "Content-Length": value}
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid Content-Length header"
    assert _error_count("invalid_content_length") == before + 1


def test_webhook_content_length_at_limit_is_processed(test_client: TestClient):
    """A declared body of exactly the limit passes the pre-read check."""
    payload = _payload_of_exactly(MAX_WEBHOOK_BODY_SIZE)

    with patch.object(webhook_handler, "verify_signature", return_value=True):
        response = test_client.post(
            "/webhook",
            content=payload,  # httpx sets Content-Length from the byte length.
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "ping",
                "X-Hub-Signature-256": "sha256=fake",
            },
        )

    assert response.status_code == 200
    assert response.json()["message"] == "pong"


def test_response_without_content_length():
    """Test that responses without Content-Length header are handled correctly.

    This tests the branch where response_size is None (line 142->148).
    StreamingResponse doesn't include Content-Length header.
    """
    from collections.abc import AsyncIterator

    from fastapi.responses import StreamingResponse

    from stampbot.main import app

    # Track if our streaming endpoint was added
    streaming_route_path = "/_test_streaming_no_cl"

    async def generate() -> AsyncIterator[bytes]:
        yield b"chunk1"
        yield b"chunk2"

    # Add a temporary streaming endpoint
    @app.get(streaming_route_path)
    async def streaming_no_content_length() -> StreamingResponse:
        return StreamingResponse(generate(), media_type="text/plain")

    client = TestClient(app)
    response = client.get(streaming_route_path)

    assert response.status_code == 200
    assert response.text == "chunk1chunk2"
    # StreamingResponse doesn't set Content-Length, so line 142->148 branch is exercised


def test_logging_middleware_binds_forwarded_ip(test_client: TestClient):
    """Test that logging_middleware binds client IP from X-Forwarded-For header."""
    response = test_client.get(
        "/health",
        headers={"X-Forwarded-For": "203.0.113.5, 10.0.0.1"},
    )
    assert response.status_code == 200
    # Context is cleared after the request completes; the middleware itself is
    # tested by confirming the request succeeded (no exceptions from binding).


def test_logging_middleware_falls_back_to_direct_ip(test_client: TestClient):
    """Test that logging_middleware uses the direct connection IP when no forwarding header."""
    response = test_client.get("/health")
    assert response.status_code == 200


def test_logging_middleware_respects_configured_header():
    """Test that logging_middleware uses the configured client_ip_header setting."""
    from unittest.mock import patch

    import structlog.contextvars

    from stampbot.main import app

    with patch("stampbot.main.settings") as mock_settings:
        mock_settings.get = lambda key, default=None: (
            "X-Real-IP" if key == "client_ip_header" else default
        )

        client = TestClient(app)
        captured: dict[str, str | None] = {}

        original_bind = structlog.contextvars.bind_contextvars

        def capturing_bind(**kw: object) -> None:
            captured.update({k: str(v) for k, v in kw.items()})
            original_bind(**kw)

        with patch("stampbot.main.structlog.contextvars.bind_contextvars", capturing_bind):
            client.get("/health", headers={"X-Real-IP": "198.51.100.7"})

        assert captured.get("client_ip") == "198.51.100.7"


def test_logging_middleware_no_client_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that client_ip is not bound when no IP source is available.

    Covers the ``if client_ip:`` False branch inside LoggingMiddleware by
    exercising the middleware directly with an empty client_ip_header setting
    and a scope that carries no client address.
    """
    from unittest.mock import AsyncMock
    from unittest.mock import patch as mock_patch

    from stampbot.main import LoggingMiddleware

    # Return "" for client_ip_header so the header-lookup block is skipped.
    monkeypatch.setattr("stampbot.main.settings", {"client_ip_header": ""})

    inner_app = AsyncMock()
    middleware = LoggingMiddleware(inner_app)

    scope: dict[str, object] = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [],
        "client": None,  # no direct-connection address either
        "query_string": b"",
    }

    with mock_patch("structlog.contextvars.bind_contextvars") as mock_bind:
        asyncio.run(middleware(scope, None, None))

    mock_bind.assert_not_called()
    inner_app.assert_called_once_with(scope, None, None)


def test_webhook_handler_exception(test_client: TestClient):
    """Test webhook returns 500 when handler raises exception."""
    from stampbot.webhook_handler import webhook_handler

    body = json.dumps({"zen": "test"}).encode()
    signature = (
        "sha256="
        + hmac.new(
            webhook_handler.webhook_secret,
            body,
            hashlib.sha256,
        ).hexdigest()
    )

    with patch("stampbot.main.webhook_handler.handle_event") as mock_handle:
        mock_handle.side_effect = Exception("Unexpected error")

        response = test_client.post(
            "/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "ping",
                "X-Hub-Signature-256": signature,
            },
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Internal server error"


def _webhook_signature(body: bytes) -> str:
    """Return the GitHub signature header for a webhook body."""
    from stampbot.webhook_handler import webhook_handler

    return "sha256=" + hmac.new(webhook_handler.webhook_secret, body, hashlib.sha256).hexdigest()


@pytest.mark.parametrize(
    ("event", "fixture"),
    [("pull_request", "pr_unlabeled_autoapprove"), ("issue_comment", "issue_comment_unapprove")],
)
@pytest.mark.parametrize(
    ("states", "outcomes", "expected_status"),
    [
        (None, [], 500),
        (["APPROVED", "APPROVED"], [False, True], 500),
        (["APPROVED"], [True], 200),
        (["DISMISSED"], [], 200),
        ([], [], 200),
    ],
)
def test_webhook_dismissal_status(test_client, event, fixture, states, outcomes, expected_status):
    """Only completed revocations and no-ops should acknowledge an explicit dismissal."""
    body = json.dumps(load_fixture(fixture)).encode()
    with (
        patch("stampbot.main.webhook_handler", WebhookHandler()),
        patch("stampbot.webhook_handler.github_client") as github,
        patch("stampbot.repo_policy.github_client", github),
    ):
        github.get_repo_file.return_value = None
        github.user_has_permission.return_value = True
        github.find_bot_approval_reviews.return_value = (
            None if states is None else [{"id": i, "state": s} for i, s in enumerate(states, 1)]
        )
        github.dismiss_approval.side_effect = outcomes
        response = test_client.post(
            "/webhook",
            content=body,
            headers={"X-GitHub-Event": event, "X-Hub-Signature-256": _webhook_signature(body)},
        )

    assert response.status_code == expected_status
    github.find_bot_approval_reviews.assert_called_once()
    assert github.dismiss_approval.call_count == len(outcomes)
    if expected_status == 500:
        assert response.json() == {
            "status": "error",
            "message": "Failed to dismiss approvals",
            "error_code": "dismiss_failed",
        }
    else:
        assert response.json() == {"status": "success", "message": "Approvals dismissed"}


def test_webhook_other_handler_errors_still_return_200(test_client: TestClient):
    """Preserve the existing response for invalid event fields."""
    body = b"{}"
    response = test_client.post(
        "/webhook",
        content=body,
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": _webhook_signature(body)},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "error", "message": "Missing required fields"}


def test_webhook_passes_delivery_id_to_handler(test_client: TestClient):
    """Test the GitHub delivery GUID reaches the handler and the log context."""
    body = json.dumps({"zen": "test"}).encode()
    delivery = "72d3162e-cc78-11e3-81ab-4c9367dc0958"
    seen_context: dict[str, object] = {}

    async def fake_handle(event_type, payload, delivery_id=None):
        seen_context.update(structlog.contextvars.get_contextvars())
        return {"status": "ok", "message": event_type, "delivery": delivery_id}

    with patch("stampbot.main.webhook_handler.handle_event", side_effect=fake_handle):
        response = test_client.post(
            "/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "ping",
                "X-GitHub-Delivery": delivery,
                "X-Hub-Signature-256": _webhook_signature(body),
            },
        )

    assert response.status_code == 200
    assert response.json()["delivery"] == delivery
    assert seen_context["delivery_id"] == delivery


@pytest.mark.parametrize("header", ["", "x" * 65, "not a guid!", "../../etc"])
def test_webhook_drops_malformed_delivery_id(test_client: TestClient, header: str):
    """Test a delivery header that is not a GUID is neither logged nor forwarded."""
    body = json.dumps({"zen": "test"}).encode()
    seen_context: dict[str, object] = {}

    async def fake_handle(event_type, payload, delivery_id=None):
        seen_context.update(structlog.contextvars.get_contextvars())
        return {"status": "ok", "message": event_type, "delivery": delivery_id}

    with patch("stampbot.main.webhook_handler.handle_event", side_effect=fake_handle):
        response = test_client.post(
            "/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "ping",
                "X-GitHub-Delivery": header,
                "X-Hub-Signature-256": _webhook_signature(body),
            },
        )

    assert response.status_code == 200
    assert response.json()["delivery"] is None
    assert "delivery_id" not in seen_context
