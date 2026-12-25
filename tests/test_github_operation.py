"""Tests for the wrapper that traces, times, and counts GitHub operations."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from github.GithubException import GithubException
from prometheus_client import REGISTRY

from stampbot.github_client import GitHubAppClient

INSTALLATION_ID = 777


def counted(operation: str) -> dict[str, float]:
    """Return the request counter for one operation by status, and the timing count."""
    values = {
        sample.labels["status"]: sample.value
        for metric in REGISTRY.collect()
        if metric.name == "stampbot_github_api_requests"
        for sample in metric.samples
        if sample.name.endswith("_total") and sample.labels["operation"] == operation
    }
    timed = REGISTRY.get_sample_value(
        "stampbot_github_api_request_duration_seconds_count", {"operation": operation}
    )
    return {**values, "timed": timed or 0.0}


def change(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    """Return only the values that moved."""
    return {
        key: value - before.get(key, 0)
        for key, value in after.items()
        if value != before.get(key, 0)
    }


@pytest.fixture
def github() -> Mock:
    """Create the PyGithub client that every operation receives."""
    client = Mock()
    client.requester.rate_limiting = (4999, 5000)
    return client


@pytest.fixture
def app(github):
    """Create an App client whose installation client is a mock."""
    app = GitHubAppClient()
    with patch.object(app, "_get_installation_client", return_value=github):
        yield app


def test_undecodable_file_counts_once_as_an_error(app, github):
    """Test a policy file that isn't UTF-8 isn't also counted as a success."""
    github.get_repo.return_value.get_contents.return_value.decoded_content = b"\xff"
    before = counted("get_file")

    with pytest.raises(UnicodeDecodeError):
        app.get_repo_file(INSTALLATION_ID, "owner/repo", "stampbot.toml")

    assert change(before, counted("get_file")) == {"error": 1, "timed": 1}


def test_failed_authentication_counts_as_a_failed_operation(app):
    """Test an operation that never got a client is still counted and timed."""
    before = counted("approve")

    with patch.object(app, "_get_installation_client", side_effect=GithubException(401, {}, None)):
        assert app.approve_pr(INSTALLATION_ID, "owner/repo", 1, head_sha="abc") is False

    assert change(before, counted("approve")) == {"failure": 1, "timed": 1}


def test_missing_label_keeps_its_failure_status(app, github):
    """Test a label 404 counts as a failed request although it answers the question."""
    label = github.get_repo.return_value.get_label.return_value
    label.complete.side_effect = GithubException(404, {}, None)
    before = counted("get_label")

    assert app.repo_has_label(INSTALLATION_ID, "owner/repo", "stamp") is False

    assert change(before, counted("get_label")) == {"failure": 1, "timed": 1}


def test_failure_log_redacts_tokens(app, github):
    """Test the shared failure log never quotes a credential."""
    github.get_repo.side_effect = RuntimeError("bad credential ghs_" + "a" * 36)

    with patch("stampbot.github_client.logger") as logger:
        assert app.get_pr_head_sha(INSTALLATION_ID, "owner/repo", 7) is None

    message, *args = logger.error.call_args.args
    assert message % tuple(args) == (
        "Failed to get head SHA for PR #7 in owner/repo: bad credential [REDACTED]"
    )
    assert logger.error.call_args.kwargs["extra"] == {
        "repo": "owner/repo",
        "pr_number": 7,
        "installation_id": INSTALLATION_ID,
        "error": "bad credential [REDACTED]",
    }
