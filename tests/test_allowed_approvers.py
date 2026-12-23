# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Check who may request reviews through labels and ChatOps."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from stampbot.config import REPO_CONFIG_DEFAULTS, RepoConfig
from stampbot.github_client import TeamLookup
from tests.conftest import load_fixture, load_org_fixture

if TYPE_CHECKING:
    from stampbot.webhook_handler import WebhookHandler


@pytest.mark.asyncio
class TestAllowedApprovers:
    """Exercise the two review paths with the configured actor filter."""

    @pytest.mark.parametrize(
        ("author", "actor", "expected"),
        [
            ("contributor", "@MAINTAINER", True),
            ("maintainer", "maintainer", False),
            ("contributor", "contributor", False),
        ],
    )
    async def test_label_actor_and_author_are_independent(
        self,
        webhook_handler: WebhookHandler,
        mock_github_client: MagicMock,
        author: str,
        actor: str,
        expected: bool,
    ) -> None:
        """Both the PR author and the person applying the label must qualify."""
        mock_github_client.get_repo_file.return_value = (
            f'allowed_authors = ["{author}"]\nallowed_approvers = ["{actor}"]'
        )
        result = await webhook_handler.handle_event(
            "pull_request", load_fixture("pr_labeled_autoapprove")
        )
        assert (result["status"] == "success") is expected
        assert mock_github_client.approve_pr.call_count == int(expected)
        mock_github_client.check_team_membership.assert_not_called()

    @pytest.mark.parametrize(
        "sender",
        [
            None,
            {},
            {"login": "maintainer"},
            {"id": True, "login": "maintainer"},
            {"id": 12, "login": "  "},
        ],
    )
    async def test_incomplete_label_identity(
        self, webhook_handler: WebhookHandler, mock_github_client: MagicMock, sender: object
    ) -> None:
        """An incomplete sender cannot authorize the label."""
        payload = load_fixture("pr_labeled_autoapprove")
        payload["sender"] = sender
        mock_github_client.get_repo_file.return_value = 'allowed_approvers = ["maintainer"]'
        result = await webhook_handler.handle_event("pull_request", payload)
        assert result["status"] == "ignored"
        mock_github_client.approve_pr.assert_not_called()

    @pytest.mark.parametrize(
        ("action", "label"),
        [
            ("opened", None),
            ("reopened", None),
            ("synchronize", None),
            ("labeled", "unrelated"),
            ("labeled", "stamp"),
        ],
    )
    async def test_only_the_matching_label_event_can_approve(
        self,
        webhook_handler: WebhookHandler,
        mock_github_client: MagicMock,
        action: str,
        label: str | None,
    ) -> None:
        """A label in the snapshot supplies no evidence of who added it."""
        payload = load_fixture("pr_labeled_autoapprove")
        payload["action"] = action
        payload["label"] = {"name": label}
        mock_github_client.get_repo_file.return_value = (
            'allowed_approvers = ["maintainer"]\nreapprove = true'
        )
        await webhook_handler.handle_event("pull_request", payload)
        mock_github_client.find_bot_approval_reviews.assert_not_called()
        mock_github_client.approve_pr.assert_not_called()

    async def test_removing_label_still_revokes(
        self, webhook_handler: WebhookHandler, mock_github_client: MagicMock
    ) -> None:
        """The filter must not leave an approval active after its label is removed."""
        mock_github_client.get_repo_file.return_value = 'allowed_approvers = ["someone-else"]'
        mock_github_client.find_bot_approval_reviews.return_value = [
            {"id": 111, "state": "APPROVED", "commit_id": "abc123def456"}
        ]
        await webhook_handler.handle_event("pull_request", load_fixture("pr_unlabeled_autoapprove"))
        mock_github_client.dismiss_approval.assert_called_once()

    @pytest.mark.parametrize(
        ("kind", "fixture"),
        [
            ("pull_request", "pr_labeled_autoapprove"),
            ("issue_comment", "issue_comment_approve"),
            ("pull_request_review_comment", "issue_comment_approve"),
        ],
    )
    @pytest.mark.parametrize(
        ("lookup", "allowed"),
        [
            (TeamLookup(("release",)), True),
            (TeamLookup(), False),
            (TeamLookup(missing=("release",)), False),
        ],
    )
    async def test_requester_team(
        self,
        webhook_handler: WebhookHandler,
        mock_github_client: MagicMock,
        kind: str,
        fixture: str,
        lookup: TeamLookup,
        allowed: bool,
    ) -> None:
        """Only verified membership in the configured team permits review."""
        payload = load_org_fixture(fixture)
        mock_github_client.get_repo_file.return_value = 'allowed_approvers = ["@Octocat/Release"]'
        mock_github_client.check_team_membership.return_value = lookup
        result = await webhook_handler.handle_event(kind, payload)
        assert (result["status"] == "success") is allowed
        assert mock_github_client.approve_pr.call_count == int(allowed)
        mock_github_client.check_team_membership.assert_called_once_with(
            payload["installation"]["id"], "octocat", "maintainer", ["release"]
        )

    async def test_personal_repo_cannot_match_a_team(
        self, webhook_handler: WebhookHandler, mock_github_client: MagicMock
    ) -> None:
        """Personal repositories have no organization memberships."""
        mock_github_client.get_repo_file.return_value = 'allowed_approvers = ["@octocat/release"]'
        result = await webhook_handler.handle_event(
            "issue_comment", load_fixture("issue_comment_approve")
        )
        assert result["status"] == "ignored"
        mock_github_client.check_team_membership.assert_not_called()
        mock_github_client.approve_pr.assert_not_called()

    @pytest.mark.parametrize("command", ["approve", "unapprove"])
    @pytest.mark.parametrize(
        ("listed", "role_ok", "allowed"),
        [(True, True, True), (False, True, False), (True, False, False)],
    )
    async def test_command_requires_role_and_allowlist(
        self,
        webhook_handler: WebhookHandler,
        mock_github_client: MagicMock,
        command: str,
        listed: bool,
        role_ok: bool,
        allowed: bool,
    ) -> None:
        """An allowlist adds to the role requirement for both commands."""
        login = "maintainer" if listed else "another-user"
        mock_github_client.get_repo_file.return_value = (
            f'allowed_approvers = ["{login}", "@octocat/release"]\n'
            'allowed_authors = ["renovate[bot]"]\nchatops_required_permission = "admin"'
        )
        mock_github_client.user_has_permission.return_value = role_ok
        if command == "unapprove":
            mock_github_client.find_bot_approval_reviews.return_value = [
                {"id": 111, "state": "APPROVED", "commit_id": "current-head"}
            ]
        result = await webhook_handler.handle_event(
            "issue_comment", load_org_fixture("issue_comment_" + command)
        )
        assert (result["status"] == "success") is allowed
        assert mock_github_client.approve_pr.call_count == int(allowed and command == "approve")
        assert mock_github_client.dismiss_approval.call_count == int(
            allowed and command == "unapprove"
        )
        assert mock_github_client.user_has_permission.call_args.args[-1] == "admin"
        if listed:
            mock_github_client.check_team_membership.assert_not_called()

    async def test_hidden_default_approvers(
        self, webhook_handler: WebhookHandler, mock_github_client: MagicMock
    ) -> None:
        """Help explains restrictions without publishing service-wide identities."""
        payload = load_org_fixture("issue_comment_approve")
        payload["comment"]["body"] = "@stampbot help"
        defaults = {**REPO_CONFIG_DEFAULTS, "allowed_approvers": ["operator", "@octocat/private"]}
        with patch.object(RepoConfig, "_get_defaults", return_value=defaults):
            await webhook_handler.handle_event("issue_comment", payload)
        help_text = mock_github_client.create_issue_comment.call_args.args[3]
        assert "allowed_approvers" in help_text
        assert "private" not in help_text
        assert "operator" not in help_text

    async def test_foreign_team_inherited_from_defaults(
        self, webhook_handler: WebhookHandler, mock_github_client: MagicMock
    ) -> None:
        """An inherited invalid approver team stops automation without revealing its name."""
        mock_github_client.get_repo_file.return_value = 'allowed_authors = ["contributor"]'
        defaults = {**REPO_CONFIG_DEFAULTS, "allowed_approvers": ["@other/private"]}
        with patch.object(RepoConfig, "_get_defaults", return_value=defaults):
            result = await webhook_handler.handle_event(
                "pull_request", load_org_fixture("pr_opened_with_autoapprove_label")
            )
        assert result["status"] == "error"
        assert "private" not in mock_github_client.create_pr_review_comment.call_args.args[3]
        mock_github_client.approve_pr.assert_not_called()
