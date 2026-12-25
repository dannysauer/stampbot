"""Tests for the limits on comments that anyone can trigger."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from prometheus_client import REGISTRY

from stampbot.comment_limiter import COMMENTS_PER_WINDOW, WINDOW_SECONDS, CommentLimiter
from stampbot.review_requests import EventContext
from tests.conftest import load_fixture


def context(pr_number: int = 1, installation_id: int = 1) -> EventContext:
    """Build a context for one pull request."""
    return EventContext(
        installation_id=installation_id,
        repo_full_name="acme/app",
        pr_number=pr_number,
        owner_login="acme",
        owner_type="Organization",
    )


def suppressed(comment: str, reason: str) -> float:
    """Return how many comments a limit has stopped."""
    labels = {"comment": comment, "reason": reason}
    return REGISTRY.get_sample_value("stampbot_comments_suppressed_total", labels) or 0.0


def test_identical_comment_is_posted_once_per_pull_request():
    """Test a repeat is refused, while new text or another pull request isn't."""
    limiter = CommentLimiter()
    before = suppressed("help", "repeat")

    assert limiter.claim("help", context(1), "text")
    assert not limiter.claim("help", context(1), "text")
    assert limiter.claim("help", context(1), "text for a changed policy")
    assert limiter.claim("help", context(2), "text")

    assert suppressed("help", "repeat") == before + 1


def test_installation_budget_refills_as_comments_age():
    """Test the budget is per installation and covers any window, not a fixed one."""
    limiter = CommentLimiter()
    before = suppressed("config_error", "budget")
    with patch("stampbot.comment_limiter.time.monotonic") as clock:
        for number in range(COMMENTS_PER_WINDOW):
            clock.return_value = float(number)
            assert limiter.claim("config_error", context(number), "text")

        clock.return_value = WINDOW_SECONDS - 1.0
        assert not limiter.claim("config_error", context(900), "text")
        assert limiter.claim("config_error", context(900, installation_id=2), "text")

        # Only the first comment has left the window, so one more fits.
        clock.return_value = float(WINDOW_SECONDS)
        assert limiter.claim("config_error", context(900), "text")
        assert not limiter.claim("config_error", context(901), "text")

    assert suppressed("config_error", "budget") == before + 2


def test_help_requests_cannot_use_up_other_notices():
    """Test each kind of comment has its own budget."""
    limiter = CommentLimiter()
    for number in range(COMMENTS_PER_WINDOW):
        assert limiter.claim("help", context(number), "help")

    assert not limiter.claim("help", context(900), "help")
    assert limiter.claim("config_error", context(900), "error")
    assert limiter.claim("team_rule", context(900), "team")


@pytest.mark.asyncio
async def test_looping_help_posts_one_comment(webhook_handler, mock_github_client):
    """Test a commenter can't make Stampbot post help over and over."""
    payload = load_fixture("issue_comment_approve")
    payload["comment"]["body"] = "@stampbot help"

    results = [await webhook_handler.handle_event("issue_comment", payload) for _ in range(5)]

    assert [result["status"] for result in results] == ["success"] + ["ignored"] * 4
    assert results[-1]["message"] == "Help comment limit reached"
    mock_github_client.create_issue_comment.assert_called_once()


@pytest.mark.asyncio
async def test_help_can_be_asked_for_again_after_posting_failed(
    webhook_handler, mock_github_client
):
    """Test a failed post doesn't block the next request, but the budget still applies."""
    payload = load_fixture("issue_comment_approve")
    payload["comment"]["body"] = "@stampbot help"
    mock_github_client.create_issue_comment.side_effect = [False, True]

    results = [await webhook_handler.handle_event("issue_comment", payload) for _ in range(3)]
    assert [result["status"] for result in results] == ["error", "success", "ignored"]

    payload["issue"]["number"] = 2
    mock_github_client.create_issue_comment.side_effect = None
    mock_github_client.create_issue_comment.return_value = False
    for _ in range(COMMENTS_PER_WINDOW):
        await webhook_handler.handle_event("issue_comment", payload)
    assert mock_github_client.create_issue_comment.call_count == COMMENTS_PER_WINDOW


@pytest.mark.asyncio
async def test_repeated_opens_post_one_configuration_error(webhook_handler, mock_github_client):
    """Test opening the same pull request again doesn't repeat the comment."""
    payload = load_fixture("pr_opened_with_autoapprove_label")
    mock_github_client.get_repo_file.return_value = "not valid toml ["

    results = [await webhook_handler.handle_event("pull_request", payload) for _ in range(3)]

    assert {result["message"] for result in results} == {"Invalid repository configuration"}
    mock_github_client.create_pr_review_comment.assert_called_once()


@pytest.mark.asyncio
async def test_many_opened_pull_requests_stay_within_the_budget(
    webhook_handler, mock_github_client
):
    """Test opening many pull requests can't use up the installation's quota."""
    payload = load_fixture("pr_opened_with_autoapprove_label")
    mock_github_client.get_repo_file.return_value = "not valid toml ["

    for number in range(1, COMMENTS_PER_WINDOW + 10):
        payload["pull_request"]["number"] = number
        await webhook_handler.handle_event("pull_request", payload)

    assert mock_github_client.create_pr_review_comment.call_count == COMMENTS_PER_WINDOW


@pytest.mark.asyncio
async def test_spent_budget_never_blocks_a_review(webhook_handler, mock_github_client):
    """Test approvals and dismissals still work after the comments run out."""
    installation_id = load_fixture("pr_labeled_autoapprove")["installation"]["id"]
    for number in range(COMMENTS_PER_WINDOW):
        webhook_handler._comment_limiter.claim("help", context(number, installation_id), "text")

    approved = await webhook_handler.handle_event(
        "pull_request", load_fixture("pr_labeled_autoapprove")
    )

    assert approved["status"] == "success"
    mock_github_client.approve_pr.assert_called_once()
