"""Tests for logging configuration."""

import json
import logging
import os
from unittest.mock import patch

import pytest
import structlog

from stampbot.logger import configure_logging


def test_is_running_in_kubernetes_true():
    """Test K8s detection when env var is set."""
    with patch.dict(os.environ, {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}):
        from stampbot.logger import is_running_in_kubernetes

        assert is_running_in_kubernetes() is True


def test_is_running_in_kubernetes_false():
    """Test K8s detection when env var is not set."""
    env = os.environ.copy()
    env.pop("KUBERNETES_SERVICE_HOST", None)
    with patch.dict(os.environ, env, clear=True):
        from stampbot.logger import is_running_in_kubernetes

        assert is_running_in_kubernetes() is False


def test_get_log_renderer_json():
    """Test JSON renderer selection."""
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "json"
        # Need to reimport to pick up the patched settings
        from stampbot.logger import _get_log_renderer

        renderer = _get_log_renderer()
        assert isinstance(renderer, structlog.processors.JSONRenderer)


def test_get_log_renderer_console():
    """Test console renderer selection."""
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "console"
        from stampbot.logger import _get_log_renderer

        renderer = _get_log_renderer()
        assert isinstance(renderer, structlog.dev.ConsoleRenderer)


def test_get_log_renderer_auto_kubernetes():
    """Test auto renderer in Kubernetes environment."""
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "auto"
        with patch("stampbot.logger.is_running_in_kubernetes", return_value=True):
            from stampbot.logger import _get_log_renderer

            renderer = _get_log_renderer()
            assert isinstance(renderer, structlog.processors.JSONRenderer)


def test_get_log_renderer_auto_local():
    """Test auto renderer in local environment."""
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "auto"
        with patch("stampbot.logger.is_running_in_kubernetes", return_value=False):
            from stampbot.logger import _get_log_renderer

            renderer = _get_log_renderer()
            assert isinstance(renderer, structlog.dev.ConsoleRenderer)


def test_get_log_renderer_unknown_format():
    """Test fallback to JSON for unknown format."""
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "unknown_format"
        from stampbot.logger import _get_log_renderer

        renderer = _get_log_renderer()
        assert isinstance(renderer, structlog.processors.JSONRenderer)


def test_get_logger():
    """Test getting a logger instance."""
    from stampbot.logger import get_logger

    logger = get_logger("test_module")
    assert logger is not None


def test_configure_logging_leaves_trace_instrumentation_to_telemetry():
    """Test configure_logging never instruments logging itself.

    Trace fields are added by ``configure_telemetry`` after the tracer provider
    exists, so the records carry the service name. Instrumenting here would
    capture an empty service name for the life of the process.
    """
    with (
        patch("stampbot.logger.settings") as mock_settings,
        patch("opentelemetry.instrumentation.logging.LoggingInstrumentor") as mock_instrumentor,
    ):
        mock_settings.log_format = "json"
        mock_settings.log_level = "INFO"
        mock_settings.otel_enabled = True

        from stampbot.logger import configure_logging

        configure_logging()

        mock_instrumentor.return_value.instrument.assert_not_called()


def test_configure_logging_emits_logger_name(capsys):
    """Test that log records include the logger name under the "logger" key.

    The name passed to get_logger (typically __name__) should be surfaced in
    the rendered output via the add_logger_name processor.
    """
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "json"
        mock_settings.log_level = "INFO"
        mock_settings.otel_enabled = False

        from stampbot.logger import configure_logging, get_logger

        configure_logging()

        logger = get_logger("stampbot.test_module")
        logger.info("hello")

        captured = capsys.readouterr()
        assert '"logger": "stampbot.test_module"' in captured.out


def test_configure_logging_installs_stdlib_handler():
    """Test that configure_logging installs a ProcessorFormatter on the root logger.

    This ensures stdlib loggers (e.g. uvicorn) produce structured JSON output
    rather than raw plaintext.
    """
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "json"
        mock_settings.log_level = "INFO"
        mock_settings.otel_enabled = False

        from stampbot.logger import configure_logging

        configure_logging()

        root = logging.getLogger()
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, structlog.stdlib.ProcessorFormatter)


def test_uvicorns_colored_message_is_not_logged_twice(capsys):
    """Test a Uvicorn record keeps its fields but not the terminal-colored copy."""
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "json"
        mock_settings.log_level = "INFO"
        configure_logging()

    logging.getLogger("uvicorn.error").info(
        "Started process", extra={"color_message": "\x1b[36mStarted\x1b[0m", "pid": 7}
    )

    record = json.loads(capsys.readouterr().out)
    assert (record["event"], record["pid"]) == ("Started process", 7)
    assert "color_message" not in record


# Installation tokens were 40 characters until GitHub moved them to
# `ghs_APPID_JWT`, which contains dots, dashes, and underscores.
FAKE_JWT = ".".join(("eyJhbGciOiJSUzI1NiJ9", "eyJpc3MiOiJnaXRodWIifQ", "c2ln-bmF0_dXJl" * 24))
FAKE_TOKENS = {
    "opaque": "ghs_" + "x" * 36,
    "stateless": f"ghs_123456_{FAKE_JWT}",
}


@pytest.mark.parametrize("token", FAKE_TOKENS.values(), ids=FAKE_TOKENS)
@pytest.mark.parametrize("log_format", ["json", "console"])
def test_tokens_are_redacted_from_third_party_records(capsys, log_format, token):
    """Test a library's record can't carry a token out in any of its parts."""
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = log_format
        mock_settings.log_level = "DEBUG"
        configure_logging()

    try:
        raise RuntimeError(f"exchange returned {token}")
    except RuntimeError:
        logging.getLogger("github.Requester").exception(
            "POST /access_tokens ==> 201 %s",
            {"token": token},
            extra={"response": {"nested": [token]}},
        )

    output = capsys.readouterr().out
    assert "POST /access_tokens" in output
    assert "RuntimeError" in output
    assert output.count("[REDACTED]") >= 3
    assert token[-12:] not in output


def test_json_exceptions_include_the_traceback(capsys):
    """Test a JSON record explains an exception instead of naming its objects."""
    with patch("stampbot.logger.settings") as mock_settings:
        mock_settings.log_format = "json"
        mock_settings.log_level = "INFO"
        configure_logging()

    try:
        raise ValueError("broken")
    except ValueError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")

    record = json.loads(capsys.readouterr().out)
    assert record["event"] == "Exception in ASGI application"
    assert "Traceback (most recent call last)" in record["exception"]
    assert record["exception"].endswith("ValueError: broken")
