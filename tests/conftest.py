"""Pytest configuration and fixtures."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator
    from unittest.mock import MagicMock

    from stampbot.webhook_handler import WebhookHandler

# Set mock environment variables BEFORE any stampbot imports
# This ensures Settings() can be instantiated during test collection
os.environ.setdefault("STAMPBOT_APP_ID", "12345")
# Private key must start with -----BEGIN to be treated as key content (not file path)
# This is a mock RSA key for testing only - not a real key
os.environ.setdefault(
    "STAMPBOT_PRIVATE_KEY",
    """-----BEGIN RSA PRIVATE KEY-----
MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7MvDSgyCnP3k4WQiT
test-mock-key-data-for-unit-tests-only-not-a-real-key-do-not-use
-----END RSA PRIVATE KEY-----""",
)
os.environ.setdefault("STAMPBOT_WEBHOOK_SECRET", "mock-webhook-secret-for-testing")

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

# Path to fixtures directory
FIXTURES_DIR = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> dict:
    """Load a JSON fixture file by name.

    Args:
        name: Fixture filename (with or without .json extension)

    Returns:
        Parsed JSON data as a dictionary
    """
    if not name.endswith(".json"):
        name = f"{name}.json"
    fixture_path = FIXTURES_DIR / name
    with open(fixture_path) as f:
        return json.load(f)


@pytest.fixture
def test_client():
    """Create a test client for the FastAPI app."""
    from stampbot.main import app

    return TestClient(app)


@pytest.fixture
def mock_github_client() -> Iterator[MagicMock]:
    """Create a mock GitHub client, visible to the handler and the policy resolver."""
    from stampbot.github_client import TeamLookup

    with (
        patch("stampbot.webhook_handler.github_client") as mock,
        patch("stampbot.repo_policy.github_client", mock),
    ):
        # Default successful responses
        mock.get_repo_file.return_value = None  # No config file, use defaults
        mock.approve_pr.return_value = True
        mock.create_pr_review_comment.return_value = True
        mock.create_issue_comment.return_value = True
        mock.dismiss_approval.return_value = True
        mock.find_bot_approval_reviews.return_value = []
        mock.get_pr_head_sha.return_value = "current-head"
        mock.repo_has_label.return_value = True
        mock.user_has_permission.return_value = True
        mock.check_team_membership.return_value = TeamLookup()  # No memberships by default
        yield mock


def load_org_fixture(name: str) -> dict[str, Any]:
    """Load a fixture whose repository belongs to an organization."""
    payload = load_fixture(name)
    payload["repository"]["owner"]["type"] = "Organization"
    return payload


@pytest.fixture
def webhook_handler() -> WebhookHandler:
    """Create webhook handler instance."""
    from stampbot.webhook_handler import WebhookHandler

    return WebhookHandler()


@pytest.fixture
def sample_pr_payload():
    """Sample pull request webhook payload."""
    return {
        "action": "opened",
        "number": 1,
        "pull_request": {
            "number": 1,
            "title": "Test PR",
            "state": "open",
            "labels": [{"name": "autoapprove"}],
            "base": {"ref": "main"},
        },
        "repository": {
            "full_name": "owner/repo",
            "name": "repo",
            "owner": {"login": "owner"},
        },
        "installation": {"id": 12345},
    }


@pytest.fixture
def sample_comment_payload():
    """Sample issue comment webhook payload."""
    return {
        "action": "created",
        "issue": {
            "number": 1,
            "pull_request": {"url": "https://api.github.com/repos/owner/repo/pulls/1"},
        },
        "comment": {
            "body": "@stampbot approve",
            "user": {"login": "testuser", "id": 42},
        },
        "sender": {"login": "testuser", "id": 42},
        "repository": {
            "full_name": "owner/repo",
            "name": "repo",
            "owner": {"login": "owner"},
        },
        "installation": {"id": 12345},
    }
