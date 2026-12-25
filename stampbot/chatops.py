# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Read ChatOps commands from comment webhooks and describe them to users."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from stampbot.config import SERVICE_DEFAULTS_SOURCE, RepoConfig, settings
from stampbot.metrics import chatops_commands_total
from stampbot.review_requests import chatops_sender

# Security: Maximum length for user-controlled strings to prevent DoS
MAX_COMMENT_LENGTH = 65536  # 64KB - generous but prevents abuse


@dataclass(frozen=True)
class ChatOpsRequest:
    """A command that a verified user put on a pull request.

    Attributes:
        command: Word after the ``@stampbot`` mention, in lowercase.
        commenter: Login of the user who wrote the comment.
        pr_number: Pull request the comment belongs to.
    """

    command: str
    commenter: str
    pr_number: int


def parse_chatops_request(payload: dict[str, Any]) -> ChatOpsRequest | dict[str, Any]:
    """Read the command in a comment event.

    Args:
        payload: Webhook payload of a pull request comment.

    Returns:
        The request, or the webhook response for a comment without a usable one.
    """
    if payload.get("action") != "created":
        return {"status": "ignored", "message": "Not a new comment"}

    comment = payload.get("comment")
    if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
        return {"status": "ignored", "message": "Missing comment body"}
    comment_body = comment["body"]

    # Security: limit comment length to prevent DoS
    if len(comment_body) > MAX_COMMENT_LENGTH:
        return {"status": "ignored", "message": "Comment too long"}

    first_line = comment_body.partition("\n")[0].lower()
    if "@stampbot" not in first_line:
        return {"status": "ignored", "message": "Bot not mentioned"}

    # Require an unindented command on its own first line. Later lines can
    # explain it, but quoted messages and code samples cannot invoke it.
    command_match = re.fullmatch(r"@stampbot[ \t]+(\w+)[ \t]*\r?", first_line)
    if not command_match:
        chatops_commands_total.labels(command="none", status="ignored").inc()
        return {"status": "ignored", "message": "No command found"}

    commenter = chatops_sender(payload.get("sender"), comment.get("user"))
    if not commenter:
        return {"status": "ignored", "message": "Cannot verify comment author"}
    app = comment.get("performed_via_github_app")
    if isinstance(app, dict) and str(app.get("id")) == str(settings.app_id):
        return {"status": "ignored", "message": "Own comment"}

    if "pull_request" in payload.get("issue", {}):
        # GitHub treats a pull request as an issue with the same number.
        pr_number = payload["issue"].get("number")
    elif "pull_request" in payload:
        pr_number = payload["pull_request"]["number"]
    else:
        return {"status": "error", "message": "Not a PR comment"}

    return ChatOpsRequest(command_match.group(1), commenter, pr_number)


def format_help_message(repo_config: RepoConfig, owner_login: str) -> str:
    """Format a help message for the effective repository configuration.

    Args:
        repo_config: Repository configuration
        owner_login: Repository owner, shown for teams that don't name one

    Returns:
        Markdown help text.
    """
    return "\n".join(
        [
            "## Stampbot Help",
            "",
            *_command_help(repo_config),
            "",
            *_label_help(repo_config),
            *_filter_help(repo_config, owner_login),
        ]
    )


def _command_help(repo_config: RepoConfig) -> list[str]:
    """Describe the ChatOps commands and who may use them."""
    lines = [
        "### ChatOps Commands",
        "",
        "Put the command alone on the first line of a new comment.",
        "",
        "Approve and unapprove commands require "
        f"**{repo_config.chatops_required_permission}** permission or higher.",
        "",
    ]
    if repo_config.allowed_approvers:
        lines += ["Approve and unapprove also require a match in `allowed_approvers`.", ""]

    def mentions(commands: list[str]) -> str:
        return ", ".join(f"`@stampbot {command}`" for command in commands)

    return [
        *lines,
        f"- **Approve**: {mentions(repo_config.approve_commands)}",
        f"- **Unapprove**: {mentions(repo_config.unapprove_commands)}",
        "- **Help**: `@stampbot help`",
    ]


def _label_help(repo_config: RepoConfig) -> list[str]:
    """Describe which labels trigger an approval."""
    lines = ["### Label-Based Auto-Approval", ""]
    if not repo_config.auto_approve_on_label:
        return [*lines, "Label-based auto-approval is disabled in this repository."]
    lines.append(
        f"Adding any of these labels can trigger approval: {_code(repo_config.approval_labels)}"
    )
    if repo_config.allowed_approvers:
        lines.append(
            "An allowed approver must apply the label for each new approval. "
            "Pushing or reopening alone won't renew it."
        )
    return lines


def _filter_help(repo_config: RepoConfig, owner_login: str) -> list[str]:
    """Describe the filters a pull request must also pass, if there are any."""
    filters = []
    if repo_config.required_labels:
        filters.append(f"required labels: {_code(repo_config.required_labels)}")
    if repo_config.required_title_patterns:
        filters.append(f"required title patterns: {_code(repo_config.required_title_patterns)}")
    authors = repo_config.allowed_authors
    if authors and repo_config.author_filter_from_defaults and authors.teams:
        # Don't publish the operator's default team names.
        count = len(authors.teams)
        teams = (
            f"members of {count} team{'s' if count > 1 else ''} set in {SERVICE_DEFAULTS_SOURCE}"
        )
        entries = [*(f"`@{login}`" for login in authors.logins), teams]
        filters.append("allowed pull request authors: " + ", ".join(entries))
    elif authors:
        filters.append(f"allowed pull request authors: {_code(authors.describe(owner_login))}")
    if not filters:
        return []
    return ["", "Additional approval filters apply:", *(f"- {text}" for text in filters)]


def _code(values: list[str]) -> str:
    """Join values as a list of Markdown code spans."""
    return ", ".join(f"`{value}`" for value in values)
