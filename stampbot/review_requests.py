# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Interpret review requests from signed webhooks without calling GitHub."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from stampbot.config import RepoConfig


class Decision(Enum):
    """What a pull request event asks Stampbot to do."""

    APPROVE = "approve"
    REFRESH = "refresh"  # approve again only when a prior approval is stale
    DISMISS = "dismiss"
    NONE = "none"


@dataclass(frozen=True)
class PullRequestEvent:
    """The parts of a pull request webhook that policy decisions read."""

    action: str
    installation_id: int
    repo_full_name: str
    pr_number: int
    owner_login: str | None
    owner_type: str | None
    pr: dict[str, Any]
    event_label: str | None
    repo_config: RepoConfig

    @property
    def labels(self) -> list[str]:
        """Names of the labels currently on the pull request."""
        return [label["name"] for label in self.pr.get("labels", [])]

    @property
    def head_sha(self) -> str | None:
        """Current head commit, when GitHub included it."""
        head = self.pr.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        return sha if isinstance(sha, str) and sha else None

    def decide(self) -> tuple[Decision, str | None]:
        """Map a pull request event to the action Stampbot takes.

        Returns:
            The decision and the approval label it concerns, if any.
        """
        config = self.repo_config
        if not config.auto_approve_on_label:
            return Decision.NONE, None

        if self.action == "unlabeled":
            if self.event_label in config.approval_labels:
                return Decision.DISMISS, self.event_label
            return Decision.NONE, None

        labels = self.labels
        if config.allowed_approvers:
            # Only a labeled event identifies who applied that specific label.
            # A pusher, opener or sender of another label cannot speak for them.
            if (
                self.action == "labeled"
                and self.event_label in config.approval_labels
                and self.event_label in labels
            ):
                return Decision.APPROVE, self.event_label
            return Decision.NONE, None

        label = next((name for name in config.approval_labels if name in labels), None)
        if label is None:
            return Decision.NONE, None

        if self.action in ("opened", "reopened"):
            # GitHub also sends a labeled event for every label present when a
            # pull request is created. Both events approve, because a missed
            # approval costs more than a duplicate one; _approve_pr dismisses
            # any duplicate afterwards.
            return Decision.APPROVE, label

        if self.action == "labeled":
            if self.event_label in config.approval_labels:
                return Decision.APPROVE, label
            return Decision.REFRESH, label

        if self.action == "synchronize" and config.reapprove:
            return Decision.REFRESH, label

        return Decision.NONE, None


def sender_login(sender: object) -> str | None:
    """Read a nonblank login paired with a positive GitHub account ID."""
    if not isinstance(sender, dict):
        return None
    sender_id = sender.get("id")
    login = sender.get("login")
    if type(sender_id) is not int or sender_id <= 0:
        return None
    return login if isinstance(login, str) and login.strip() else None


def chatops_sender(sender: object, author: object) -> str | None:
    """Return the event sender's login only when they authored the comment.

    Args:
        sender: Sender from the signed webhook.
        author: User attributed to the comment.

    Returns:
        The sender's login if both accounts agree on ID and login.
    """
    if not isinstance(sender, dict) or not isinstance(author, dict):
        return None
    login = sender_login(sender)
    author_login = sender_login(author)
    if (
        not login
        or not author_login
        or sender["id"] != author["id"]
        or login.lower() != author_login.lower()
    ):
        return None
    return login
