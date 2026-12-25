# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Interpret review requests from signed webhooks without calling GitHub."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from stampbot.config import OPERATOR_DEFAULTS_FIX

if TYPE_CHECKING:
    from stampbot.config import RepoConfig


class Decision(Enum):
    """What a pull request event asks Stampbot to do."""

    APPROVE = "approve"
    REFRESH = "refresh"  # approve again only when a prior approval is stale
    DISMISS = "dismiss"
    NONE = "none"


@dataclass(frozen=True, kw_only=True)
class EventContext:
    """The pull request a webhook is about, and the repository that holds it.

    Attributes:
        installation_id: GitHub App installation that received the event.
        repo_full_name: Repository as ``owner/name``.
        pr_number: Pull request number.
        owner_login: Repository owner, when GitHub included it.
        owner_type: Owner account type, ``Organization`` or ``User``.
        default_branch: Branch that holds the repository's policy file.
    """

    installation_id: int
    repo_full_name: str
    pr_number: int
    owner_login: str | None
    owner_type: str | None
    default_branch: str = "main"

    @classmethod
    def from_payload(cls, payload: dict[str, Any], pr_number: int | None) -> EventContext | None:
        """Read the context from a webhook payload.

        Args:
            payload: Webhook payload.
            pr_number: Pull request number, which each event type stores elsewhere.

        Returns:
            The context, or None when the payload lacks a required field.
        """
        repo = payload.get("repository", {})
        owner = repo.get("owner", {})
        repo_full_name = repo.get("full_name")
        installation_id = payload.get("installation", {}).get("id")
        if not (pr_number and repo_full_name and installation_id):
            return None
        return cls(
            installation_id=installation_id,
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            owner_login=owner.get("login"),
            owner_type=owner.get("type"),
            default_branch=repo.get("default_branch") or "main",
        )

    @property
    def target(self) -> tuple[int, str, int]:
        """Leading arguments of every GitHub operation on this pull request."""
        return self.installation_id, self.repo_full_name, self.pr_number

    @property
    def log_fields(self) -> dict[str, Any]:
        """Structured log fields that identify the pull request."""
        return {"repo": self.repo_full_name, "pr_number": self.pr_number}


@dataclass(frozen=True, kw_only=True)
class PullRequestEvent(EventContext):
    """The parts of a pull request webhook that policy decisions read."""

    action: str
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


@dataclass(frozen=True)
class TeamProblem:
    """A team rule in the author filter that can't work.

    Attributes:
        cause: What's wrong with the rule, as a clause.
        fix: What to change, in one or two sentences.
    """

    cause: str
    fix: str

    @classmethod
    def personal_account(cls, event: PullRequestEvent) -> TeamProblem:
        """Describe a team rule in a repository that a person owns.

        Args:
            event: Pull request event the rule blocked.
        """
        teams = ", ".join(
            f"`{team.display(event.owner_login)}`"
            for team in event.repo_config.allowed_authors.teams
        )
        return cls._with_fix(
            event,
            "GitHub doesn't support teams on personal accounts",
            f"I ignored {teams}. Replace it with the logins of the people whose pull "
            "requests Stampbot should approve, such as `octocat`.",
        )

    @classmethod
    def not_found(cls, event: PullRequestEvent, team_slug: str) -> TeamProblem:
        """Describe a team rule that names a team GitHub can't find.

        Args:
            event: Pull request event the rule blocked.
            team_slug: Team GitHub couldn't find.
        """
        # Don't name the operator's default teams to repository users.
        team = (
            "one of the teams it lists"
            if event.repo_config.author_filter_from_defaults
            else f"the team `@{event.owner_login}/{team_slug}`"
        )
        return cls._with_fix(
            event,
            f"I can't find {team}",
            "Check the spelling of the team name. If it's correct, make sure "
            "the Stampbot GitHub App has read access to organization members.",
        )

    @classmethod
    def _with_fix(cls, event: PullRequestEvent, cause: str, fix: str) -> TeamProblem:
        """Aim the fix at the operator when the rule is in the service defaults."""
        from_defaults = event.repo_config.author_filter_from_defaults
        return cls(cause, OPERATOR_DEFAULTS_FIX if from_defaults else fix)

    def comment(self, source: str) -> str:
        """Return the pull request comment that explains the problem.

        Args:
            source: Plain description of where the rule is.
        """
        return (
            f"Someone added a team restriction in {source}, but {self.cause}, "
            f"so I didn't approve this pull request.\n\n{self.fix}"
        )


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
