# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Exercise supported policies and signed deliveries through the HTTP endpoint."""

import hmac
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import pytest

from stampbot.github_client import GitHubAppClient, TeamLookup
from stampbot.webhook_handler import WebhookHandler
from tests.conftest import load_fixture

HEAD_SHA = "a" * 40
Delivery = Callable[[str, dict[str, Any]], str]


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


def labeled_pr(label: str) -> dict[str, Any]:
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


def test_restricted_label_requires_a_fresh_request_on_each_head(
    github: Mock, deliver: Delivery
) -> None:
    """Upgrade a reapprove policy, then request a new review for the next commit."""
    github.get_repo_file.return_value = 'allowed_approvers = ["maintainer"]\nreapprove = true'
    payload = labeled_pr("autoapprove")
    payload["sender"] = {"id": 101, "login": "contributor"}
    assert deliver("pull_request", payload) == "ignored"
    github.approve_pr.assert_not_called()

    payload["sender"] = {"id": 102, "login": "maintainer"}
    assert deliver("pull_request", payload) == "success"
    github.find_bot_approval_reviews.return_value = [
        {"id": 1, "state": "APPROVED", "commit_id": HEAD_SHA}
    ]
    payload["pull_request"]["head"]["sha"] = "b" * 40
    payload["action"] = "synchronize"
    del payload["label"]
    assert deliver("pull_request", payload) == "ignored"
    github.approve_pr.assert_called_once()

    payload["action"] = "labeled"
    payload["label"] = {"name": "autoapprove"}
    assert deliver("pull_request", payload) == "success"
    assert github.approve_pr.call_count == 2
    assert [call.kwargs["head_sha"] for call in github.approve_pr.call_args_list] == [
        HEAD_SHA,
        "b" * 40,
    ]


@pytest.mark.parametrize("member", [False, True])
def test_team_can_request_a_review_by_command_on_own_pr(
    github: Mock, deliver: Delivery, member: bool
) -> None:
    """A command checks the commenter independently of the label author policy."""
    github.get_repo_file.return_value = """
allowed_authors = ["renovate[bot]"]
allowed_approvers = ["@octocat/release"]
approve_commands = ["ship"]
"""
    payload = load_fixture("issue_comment_approve")
    payload["repository"]["owner"]["type"] = "Organization"
    payload["issue"]["user"] = payload["sender"]
    payload["comment"]["body"] = "@stampbot ship"
    github.check_team_membership.return_value = TeamLookup(("release",) if member else ())
    assert deliver("issue_comment", payload) == ("success" if member else "ignored")
    github.user_has_permission.assert_called_once()
    github.check_team_membership.assert_called_once()
    assert github.approve_pr.call_count == int(member)
