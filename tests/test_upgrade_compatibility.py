# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Exercise supported v2.0.0 policies and signed deliveries through the HTTP endpoint."""

import hmac
import json
from unittest.mock import Mock

import pytest

from stampbot.github_client import GitHubAppClient, TeamLookup
from stampbot.webhook_handler import WebhookHandler
from tests.conftest import load_fixture

HEAD_SHA = "a" * 40


@pytest.fixture
def github(monkeypatch):
    """Keep real policy resolution and command handling, replacing only the GitHub API."""
    client = Mock(spec=GitHubAppClient)
    client.get_repo_file.return_value = None
    client.find_bot_approval_reviews.return_value = []
    client.user_has_permission.return_value = True
    client.get_pr_head_sha.return_value = HEAD_SHA
    client.approve_pr.return_value = True
    client.dismiss_approval.return_value = True
    monkeypatch.setattr("stampbot.webhook_handler.github_client", client)
    monkeypatch.setattr("stampbot.repo_policy.github_client", client)
    return client


@pytest.fixture
def deliver(test_client, monkeypatch):
    """Use a fresh policy cache and sign each event with the test App's secret."""
    handler = WebhookHandler()
    monkeypatch.setattr("stampbot.main.webhook_handler", handler)

    def post(event, payload):
        body = json.dumps(payload).encode()
        signature = hmac.digest(handler.webhook_secret, body, "sha256").hex()
        response = test_client.post(
            "/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": event,
                "X-Hub-Signature-256": f"sha256={signature}",
            },
        )
        assert response.status_code == 200
        result = response.json()
        assert isinstance(result["message"], str)
        return result["status"]

    return post


def labeled_pr(label):
    payload = load_fixture("pr_labeled_autoapprove")
    payload["label"]["name"] = label
    payload["pull_request"]["labels"] = [{"name": label}]
    payload["pull_request"]["head"]["sha"] = HEAD_SHA
    return payload


@pytest.mark.parametrize("label", ["autoapprove", "stamp"])
def test_default_approval_labels(github, deliver, label):
    assert deliver("pull_request", labeled_pr(label)) == "success"
    github.approve_pr.assert_called_once()


@pytest.mark.parametrize(
    "author_rule",
    [
        'allowed_authors = ["@contributor"]',
        'allowed_users = ["contributor"]',
        'allowed_teams = ["release-team"]',
    ],
)
def test_existing_policy_filters(github, deliver, author_rule):
    github.get_repo_file.return_value = f"""
approval_labels = ["ready-to-merge"]
auto_approve_on_label = true
required_labels = ["reviewed"]
required_title_patterns = ["^fix:"]
{author_rule}
"""
    github.check_team_membership.return_value = TeamLookup(("release-team",))
    payload = labeled_pr("ready-to-merge")
    payload["repository"]["owner"]["type"] = "Organization"
    payload["pull_request"]["title"] = "fix: align headings"

    assert deliver("pull_request", payload) == "ignored"
    github.approve_pr.assert_not_called()
    payload["pull_request"]["labels"].append({"name": "reviewed"})
    assert deliver("pull_request", payload) == "success"
    github.approve_pr.assert_called_once()


@pytest.mark.parametrize("policy", [None, "reapprove = false", "reapprove = true"])
def test_synchronize_respects_reapprove(github, deliver, policy):
    github.get_repo_file.return_value = policy
    github.find_bot_approval_reviews.return_value = [
        {"id": 1, "state": "APPROVED", "commit_id": "b" * 40}
    ]
    payload = labeled_pr("stamp")
    payload["action"] = "synchronize"
    del payload["label"]
    status = deliver("pull_request", payload)
    if policy == "reapprove = true":
        assert status == "success"
        github.approve_pr.assert_called_once()
    else:
        assert status == "ignored"
        github.approve_pr.assert_not_called()


@pytest.mark.parametrize("event", ["issue_comment", "pull_request_review_comment"])
@pytest.mark.parametrize(
    ("approve", "dismiss", "policy", "role"),
    [
        ("approve", "unapprove", None, "maintain"),
        ("stamp", "unstamp", None, "maintain"),
        (
            "ship_it",
            "hold",
            """
chatops_enabled = true
chatops_required_permission = "admin"
approve_commands = ["ship_it"]
unapprove_commands = ["hold"]
""",
            "admin",
        ),
    ],
)
def test_first_line_commands(github, deliver, event, approve, dismiss, policy, role):
    github.get_repo_file.return_value = policy
    payload = load_fixture("issue_comment_approve")
    if event == "pull_request_review_comment":
        del payload["issue"]
        payload["pull_request"] = labeled_pr("stamp")["pull_request"]
    sender = payload["sender"]
    payload["comment"]["user"] = sender.copy()
    payload["comment"]["body"] = f"@stampbot {approve}\n\nReviewed the changes."

    assert deliver(event, payload) == "success"
    github.user_has_permission.assert_called_once_with(
        12345, "octocat/hello-world", sender["login"], role
    )
    github.approve_pr.assert_called_once()
    github.dismiss_approval.assert_not_called()

    github.user_has_permission.reset_mock()
    github.find_bot_approval_reviews.return_value = [
        {"id": 7, "state": "APPROVED", "commit_id": HEAD_SHA}
    ]
    payload["comment"]["id"] += 1
    payload["comment"]["body"] = f"@stampbot {dismiss}"

    assert deliver(event, payload) == "success"
    github.user_has_permission.assert_called_once_with(
        12345, "octocat/hello-world", sender["login"], role
    )
    github.dismiss_approval.assert_called_once()
    github.approve_pr.assert_called_once()


def test_disabled_automation(github, deliver):
    github.get_repo_file.return_value = "auto_approve_on_label = false\nchatops_enabled = false"
    assert deliver("pull_request", labeled_pr("stamp")) == "ignored"
    assert deliver("issue_comment", load_fixture("issue_comment_approve")) == "ignored"
    github.approve_pr.assert_not_called()
    github.dismiss_approval.assert_not_called()
