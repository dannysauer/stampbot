# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""GitHub webhook event handling."""

import hashlib
import hmac
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi.concurrency import run_in_threadpool
from opentelemetry.trace import Span

from stampbot.chatops import ChatOpsRequest, format_help_message, parse_chatops_request
from stampbot.comment_limiter import CommentKind, CommentLimiter
from stampbot.config import (
    AUTHOR_NOT_ALLOWED,
    RepoConfig,
    repo_config_cache_seconds,
    settings,
)
from stampbot.github_client import BotReview, _sanitize_error, github_client
from stampbot.logger import get_logger
from stampbot.metrics import (
    chatops_commands_total,
    errors_total,
    pr_approval_duration_seconds,
    pr_approvals_total,
    pr_dismissal_duration_seconds,
    pr_dismissals_total,
    webhook_events_total,
)
from stampbot.repo_policy import RepoPolicyResolver, is_allowed_approver
from stampbot.review_requests import (
    Decision,
    EventContext,
    PullRequestEvent,
    TeamProblem,
    sender_login,
)
from stampbot.telemetry import add_span_attributes, create_span, set_span_error, set_span_ok

logger = get_logger(__name__)

# Pull request actions that can change Stampbot's review state. Every other
# action returns before any GitHub request is made.
PULL_REQUEST_ACTIONS = frozenset({"opened", "reopened", "labeled", "synchronize", "unlabeled"})

NO_ACTION = ("ignored", "No action needed")  # response status and message
DISMISS_FAILED = "dismiss_failed"


@dataclass(frozen=True)
class Outcome:
    """How an event ended, for the webhook response and the handler's span."""

    status: str
    message: str
    attributes: dict[str, Any]
    error_code: str | None = None

    def close(self, span: Span | None) -> dict[str, Any]:
        """Record the outcome on the handler's span and return the response."""
        add_span_attributes(span, self.attributes)
        set_span_ok(span)
        response = {"status": self.status, "message": self.message}
        return {**response, "error_code": self.error_code} if self.error_code else response


def _dismissal(attributes: dict[str, Any], success: bool) -> Outcome:
    """Report a dismissal, marking a failed one apart from other handler errors."""
    if success:
        return Outcome("success", "Approvals dismissed", attributes)
    return Outcome("error", "Failed to dismiss approvals", attributes, DISMISS_FAILED)


def _count_command(command: str, success: bool) -> None:
    """Count one ChatOps command that Stampbot carried out or failed to."""
    status = "success" if success else "failure"
    chatops_commands_total.labels(command=command, status=status).inc()


class WebhookHandler:
    """Handle GitHub webhook events."""

    def __init__(self) -> None:
        """Initialize webhook handler (lazy initialization)."""
        self._webhook_secret: bytes | None = None
        self._comment_limiter = CommentLimiter()
        self._policy = RepoPolicyResolver(repo_config_cache_seconds())

    @property
    def webhook_secret(self) -> bytes:
        """Get webhook secret, initializing if needed.

        Returns:
            Webhook secret as bytes.

        Raises:
            RuntimeError: If webhook secret is not configured.
        """
        if self._webhook_secret is None:
            if not settings.webhook_secret:
                raise RuntimeError(
                    "Webhook secret not configured. Visit /setup to create your GitHub App."
                )
            self._webhook_secret = settings.webhook_secret.encode()
        return self._webhook_secret

    def verify_signature(self, payload: bytes, signature: str) -> bool:
        """Verify GitHub webhook signature.

        Args:
            payload: Request payload
            signature: X-Hub-Signature-256 header value

        Returns:
            True if signature is valid
        """
        if not signature:
            return False

        expected_signature = (
            "sha256=" + hmac.new(self.webhook_secret, payload, hashlib.sha256).hexdigest()
        )

        try:
            return hmac.compare_digest(expected_signature, signature)
        except TypeError:
            return False

    async def handle_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        delivery_id: str | None = None,
    ) -> dict[str, Any]:
        """Handle webhook event.

        Args:
            event_type: GitHub event type (X-GitHub-Event header)
            payload: Event payload
            delivery_id: GitHub delivery GUID (X-GitHub-Delivery header), used to
                correlate traces with GitHub's delivery log

        Returns:
            Response dictionary
        """
        action = payload.get("action", "")

        # Track webhook event
        webhook_events_total.labels(event_type=event_type, action=action).inc()

        span_attributes: dict[str, Any] = {
            "webhook.event_type": event_type,
            "webhook.action": action,
        }
        if delivery_id:
            span_attributes["github.delivery_id"] = delivery_id

        with create_span("webhook.handle_event", span_attributes) as span:
            logger.info(
                "Received %s event",
                event_type,
                extra={"event_type": event_type, "action": action},
            )

            # Route to appropriate handler
            if event_type == "pull_request":
                result = await self._handle_pull_request(payload)
            elif event_type == "pull_request_review_comment":
                result = await self._handle_pr_comment(payload)
            elif event_type == "issue_comment":
                # Issue comments can be on PRs too
                if "pull_request" in payload.get("issue", {}):
                    result = await self._handle_pr_comment(payload)
                else:
                    result = {"status": "ignored", "message": "Not a PR comment"}
            elif event_type == "ping":
                result = {"status": "ok", "message": "pong"}
            else:
                result = {"status": "ignored", "message": f"Event type {event_type} not handled"}

            add_span_attributes(span, {"webhook.result_status": result.get("status", "unknown")})
            set_span_ok(span)

            return result

    async def _handle_pull_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle pull request events.

        Args:
            payload: Event payload

        Returns:
            Response dictionary
        """
        action = payload.get("action")
        pr = payload.get("pull_request", {})
        with create_span(
            "webhook.handle_pull_request",
            {
                "github.repo": payload.get("repository", {}).get("full_name") or "unknown",
                "github.pr_number": pr.get("number") or 0,
                "github.action": action or "unknown",
            },
        ) as span:
            context = EventContext.from_payload(payload, pr.get("number"))
            if context is None:
                logger.warning("Missing required fields in PR event")
                return Outcome(
                    "error", "Missing required fields", {"webhook.result": "missing_fields"}
                ).close(span)

            if action not in PULL_REQUEST_ACTIONS:
                # Edits, review requests, closes, and similar actions never change
                # review state, so they must not cost a policy read.
                return Outcome(
                    "ignored", f"Action {action} not handled", {"webhook.result": "action_ignored"}
                ).close(span)

            repo_config = await self._policy.get(context)
            if repo_config.config_error:
                return (
                    await self._report_config_error(context, action, repo_config.config_error)
                ).close(span)

            event = PullRequestEvent(
                **vars(context),
                action=action,
                pr=pr,
                event_label=payload.get("label", {}).get("name"),
                repo_config=repo_config,
            )
            result = await self._act_on_labels(event, sender_login(payload.get("sender")))
            if action == "opened":
                # This only produces an operator warning, so it runs after the
                # review decision instead of delaying it.
                await self._warn_missing_approval_labels(event)
            return result.close(span)

    async def _post_limited(
        self,
        kind: CommentKind,
        context: EventContext,
        body: str,
        post: Callable[[int, str, int, str], bool],
    ) -> bool | None:
        """Post a comment that people without access can cause, within its limits.

        Args:
            kind: What the comment is, for its budget and the metrics
            context: Pull request the comment is for
            body: Comment text
            post: Client method that posts it

        Returns:
            Whether GitHub accepted the comment, or None when a limit stopped it
        """
        if not self._comment_limiter.claim(kind, context, body):
            return None
        posted = await run_in_threadpool(post, *context.target, body)
        if not posted:
            self._comment_limiter.forget(context, body)
        return posted

    async def _report_config_error(
        self, context: EventContext, action: str, config_error: str
    ) -> Outcome:
        """Refuse an event for a repository whose policy can't be used.

        Args:
            context: Pull request the event is about
            action: Webhook action
            config_error: Error that repository users may see

        Returns:
            How the event ended
        """
        logger.warning(
            "Invalid Stampbot configuration for %s: %s",
            context.repo_full_name,
            config_error,
            extra={"repo": context.repo_full_name, "error": config_error},
        )
        body = (
            "Stampbot configuration error:\n\n"
            f"{config_error}\n\n"
            "Please fix the configuration to re-enable automation."
        )
        if action == "opened":
            await self._post_limited(
                "config_error", context, body, github_client.create_pr_review_comment
            )
        return Outcome(
            "error",
            "Invalid repository configuration",
            {"webhook.result": "config_error", "webhook.config_error": config_error},
        )

    async def _act_on_labels(self, event: PullRequestEvent, sender: str | None) -> Outcome:
        """Approve, refresh, or dismiss as the event's labels ask.

        Args:
            event: Pull request event
            sender: Verified login of whoever caused the event

        Returns:
            How the event ended
        """
        decision, label = event.decide()
        if decision is Decision.APPROVE and label:
            if not await is_allowed_approver(event.repo_config.allowed_approvers, sender, event):
                return Outcome(
                    "ignored",
                    "Label sender is not allowed",
                    {"webhook.result": "approver_not_allowed"},
                )
            return await self._approve_for_label(event, label)
        if decision is Decision.REFRESH and label:
            return await self._refresh_for_label(event, label)
        if decision is Decision.DISMISS and label:
            return await self._dismiss_for_label(event, label)
        return Outcome(*NO_ACTION, {"webhook.result": "no_action"})

    async def _report_team_problem(self, event: PullRequestEvent, problem: TeamProblem) -> None:
        """Tell the pull request why a team rule kept Stampbot from approving.

        Only an added approval label or a reopened pull request gets a comment,
        so the comment appears once per request for approval instead of once
        per push or label change.

        Args:
            event: Pull request event whose approval was blocked.
            problem: What's wrong with the team rule and how to fix it.
        """
        source = event.repo_config.author_filter_source
        logger.warning(
            "Team rule in %s blocked approval of PR #%d: %s",
            source,
            event.pr_number,
            problem.cause,
            extra=event.log_fields,
        )
        requested = event.action == "reopened" or (
            event.action == "labeled" and event.event_label in event.repo_config.approval_labels
        )
        if requested:
            await self._post_limited(
                "team_rule", event, problem.comment(source), github_client.create_issue_comment
            )

    async def _refresh_for_label(self, event: PullRequestEvent, label: str) -> Outcome:
        """Approve again only when a prior Stampbot approval no longer covers the head.

        Args:
            event: Pull request event
            label: Approval label present on the pull request

        Returns:
            How the event ended
        """
        reviews = await run_in_threadpool(github_client.find_bot_approval_reviews, *event.target)
        if reviews is None:
            # GitHub could not be read. Approving may create a duplicate that
            # the cleanup removes; skipping could miss an approval for good.
            logger.warning(
                "Could not read reviews for PR #%d in %s; approving without a refresh check",
                event.pr_number,
                event.repo_full_name,
                extra=event.log_fields,
            )
        elif not reviews or self._active_approvals_for_head(reviews, event.head_sha):
            # Stampbot never approved, or its approval still covers the head.
            return Outcome(*NO_ACTION, {"webhook.result": "no_action"})
        return await self._approve_for_label(event, label, skip_existing_check=True)

    async def _approve_for_label(
        self,
        event: PullRequestEvent,
        label: str,
        skip_existing_check: bool = False,
    ) -> Outcome:
        """Approve a pull request that carries an approval label, if it is eligible.

        Args:
            event: Pull request event
            label: Approval label that triggered the approval
            skip_existing_check: Whether the caller already checked for an active approval

        Returns:
            How the event ended
        """
        pr_author = event.pr.get("user", {}).get("login", "")
        author_team_slugs, team_problem = await self._look_up_author_teams(event, pr_author)
        is_eligible, reason = await run_in_threadpool(
            event.repo_config.is_pr_eligible,
            event.labels,
            event.pr.get("title", ""),
            pr_author,
            author_team_slugs,
        )
        if not is_eligible:
            logger.info(
                "PR #%d not eligible for auto-approval: %s",
                event.pr_number,
                reason,
                extra={**event.log_fields, "pr_author": pr_author, "reason": reason},
            )
            if team_problem and reason == AUTHOR_NOT_ALLOWED:
                await self._report_team_problem(event, team_problem)
            return Outcome(
                "ignored",
                f"PR not eligible: {reason}",
                {"webhook.result": "not_eligible", "webhook.ineligible_reason": reason},
            )

        logger.info(
            "PR #%d has approval label: %s",
            event.pr_number,
            label,
            extra={**event.log_fields, "label": label},
        )
        success = await self._approve_pr(
            event,
            f"Auto-approved by Stampbot (label: {label})",
            "label",
            skip_existing_check=skip_existing_check,
            head_sha=event.head_sha,
        )
        return Outcome(
            "success" if success else "error",
            f"PR approved via label: {label}" if success else "Failed to approve PR",
            {
                "webhook.result": "approved" if success else "approval_failed",
                "webhook.trigger_label": label,
            },
        )

    async def _look_up_author_teams(
        self, event: PullRequestEvent, pr_author: str
    ) -> tuple[list[str] | None, TeamProblem | None]:
        """Check the author against the teams in the author filter, if that matters.

        Args:
            event: Pull request event
            pr_author: Pull request author's login

        Returns:
            The listed teams the author belongs to, or None when no lookup ran,
            and the problem when a team rule can't work.
        """
        config = event.repo_config
        if not config.needs_team_check(pr_author):
            return None, None
        if event.owner_type == "User":
            return None, TeamProblem.personal_account(event)
        if not event.owner_login:
            return None, None
        lookup = await run_in_threadpool(
            github_client.check_team_membership,
            event.installation_id,
            event.owner_login,
            pr_author,
            config.allowed_authors.team_slugs(),
        )
        problem = TeamProblem.not_found(event, lookup.missing[0]) if lookup.missing else None
        return list(lookup.member_of), problem

    async def _dismiss_for_label(self, event: PullRequestEvent, label: str) -> Outcome:
        """Dismiss Stampbot approvals after an approval label was removed.

        Args:
            event: Pull request event
            label: Approval label that was removed

        Returns:
            How the event ended
        """
        logger.info(
            "Approval label %s removed from PR #%d",
            label,
            event.pr_number,
            extra={**event.log_fields, "label": label},
        )
        success = await self._dismiss_approvals(event, f"Label {label} removed", "label_removed")
        return _dismissal(
            {
                "webhook.result": "dismissed" if success else "dismiss_failed",
                "webhook.removed_label": label,
            },
            success,
        )

    async def _warn_missing_approval_labels(self, event: PullRequestEvent) -> None:
        """Warn when a configured approval label does not exist in the repository.

        Labels already present on the pull request exist by definition, so only
        the remaining configured labels are looked up.

        Args:
            event: Pull request event
        """
        present = event.labels
        for label in event.repo_config.approval_labels:
            if label in present:
                continue
            label_exists = await run_in_threadpool(
                github_client.repo_has_label, event.installation_id, event.repo_full_name, label
            )
            if label_exists is False:
                logger.warning(
                    "Approval label %s not found in %s",
                    label,
                    event.repo_full_name,
                    extra={"repo": event.repo_full_name, "label": label},
                )

    def _active_approvals_for_head(
        self,
        reviews: list[BotReview],
        head_sha: str | None,
        *,
        proven_only: bool = False,
    ) -> list[int]:
        """Return the IDs of Stampbot approvals that cover the current head, oldest first.

        By default an approval whose commit GitHub did not report, or a head
        Stampbot does not know, counts as covering the head: Stampbot never
        assumes an approval is stale without proof, so it never approves twice
        on a guess. ``proven_only`` inverts that bias for destructive use: only
        an approval whose commit is known to equal a known head qualifies, so
        nothing is dismissed on a guess either.

        Args:
            reviews: Bot review states.
            head_sha: Current PR head SHA.
            proven_only: Require a known commit that equals a known head.

        Returns:
            Sorted review IDs. GitHub assigns review IDs in creation order.
        """

        def covers_head(review: BotReview) -> bool:
            commit = review.get("commit_id")
            if proven_only:
                return bool(head_sha) and commit == head_sha
            return not head_sha or not commit or commit == head_sha

        return sorted(
            review["id"]
            for review in reviews
            if review["state"] == "APPROVED" and covers_head(review)
        )

    async def _handle_pr_comment(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle PR comment events for chatops.

        Args:
            payload: Event payload

        Returns:
            Response dictionary
        """
        request = parse_chatops_request(payload)
        if not isinstance(request, ChatOpsRequest):
            return request

        with create_span(
            "webhook.handle_chatops",
            {
                "github.repo": payload.get("repository", {}).get("full_name") or "unknown",
                "github.pr_number": request.pr_number,
                "chatops.commenter": request.commenter,
            },
        ) as span:
            context = EventContext.from_payload(payload, request.pr_number)
            if context is None:
                logger.warning("Missing required fields in comment event")
                return Outcome(
                    "error", "Missing required fields", {"chatops.result": "missing_fields"}
                ).close(span)

            repo_config = await self._policy.get(context)
            if repo_config.config_error:
                return Outcome(
                    "error",
                    "Invalid repository configuration",
                    {
                        "chatops.result": "config_error",
                        "chatops.config_error": repo_config.config_error,
                    },
                ).close(span)
            if not repo_config.chatops_enabled:
                return Outcome(
                    "ignored", "Chatops not enabled", {"chatops.result": "disabled"}
                ).close(span)

            add_span_attributes(span, {"chatops.command": request.command})
            return (await self._run_command(context, request, repo_config)).close(span)

    async def _run_command(
        self,
        context: EventContext,
        request: ChatOpsRequest,
        repo_config: RepoConfig,
    ) -> Outcome:
        """Run one ChatOps command if the commenter may use it.

        Args:
            context: Pull request the comment is on
            request: Command and commenter
            repo_config: Repository policy

        Returns:
            How the event ended
        """
        if request.command == "help":
            return await self._run_help(context, repo_config)

        approves = request.command in repo_config.approve_commands
        if not approves and request.command not in repo_config.unapprove_commands:
            chatops_commands_total.labels(command="unknown", status="ignored").inc()
            return Outcome(
                "ignored",
                f"Unknown command: {request.command}",
                {"chatops.result": "unknown_command"},
            )

        denial = await self._command_denial(context, request.commenter, repo_config)
        if denial:
            reason, message = denial
            chatops_commands_total.labels(command=request.command, status="forbidden").inc()
            return Outcome(
                "ignored",
                message,
                {
                    "chatops.result": reason,
                    "chatops.required_permission": repo_config.chatops_required_permission,
                },
            )
        if approves:
            return await self._run_approve(context, request.commenter)
        return await self._run_unapprove(context, request.commenter)

    @staticmethod
    async def _command_denial(
        context: EventContext, commenter: str, repo_config: RepoConfig
    ) -> tuple[str, str] | None:
        """Decide whether a commenter may approve or unapprove.

        Args:
            context: Pull request the comment is on
            commenter: Verified login of the commenter
            repo_config: Repository policy

        Returns:
            None when allowed, else the reason for the trace and the message.
        """
        has_permission = await run_in_threadpool(
            github_client.user_has_permission,
            context.installation_id,
            context.repo_full_name,
            commenter,
            repo_config.chatops_required_permission,
        )
        if not has_permission:
            return "forbidden", "Insufficient permissions for ChatOps commands"
        if not await is_allowed_approver(repo_config.allowed_approvers, commenter, context):
            return "approver_not_allowed", "Commenter is not an allowed approver"
        return None

    async def _run_help(self, context: EventContext, repo_config: RepoConfig) -> Outcome:
        """Post help that describes the repository's effective policy.

        Args:
            context: Pull request the comment is on
            repo_config: Repository policy

        Returns:
            How the event ended
        """
        body = format_help_message(repo_config, context.repo_full_name.split("/")[0])
        success = await self._post_limited(
            "help", context, body, github_client.create_issue_comment
        )
        if success is None:
            chatops_commands_total.labels(command="help", status="throttled").inc()
            return Outcome(
                "ignored", "Help comment limit reached", {"chatops.result": "help_throttled"}
            )
        _count_command("help", success)
        return Outcome(
            "success" if success else "error",
            "Help message posted" if success else "Failed to post help message",
            {"chatops.result": "help_posted" if success else "help_failed"},
        )

    async def _run_approve(self, context: EventContext, commenter: str) -> Outcome:
        """Approve the current head of the pull request.

        Args:
            context: Pull request the comment is on
            commenter: Verified login of the commenter

        Returns:
            How the event ended
        """
        head_sha = await run_in_threadpool(github_client.get_pr_head_sha, *context.target)
        success = await self._approve_pr(
            context, f"Approved by @{commenter} via chatops", "chatops", head_sha=head_sha
        )
        _count_command("approve", success)
        return Outcome(
            "success" if success else "error",
            "PR approved" if success else "Failed to approve PR",
            {"chatops.result": "approved" if success else "approval_failed"},
        )

    async def _run_unapprove(self, context: EventContext, commenter: str) -> Outcome:
        """Dismiss every active Stampbot approval on the pull request.

        Args:
            context: Pull request the comment is on
            commenter: Verified login of the commenter

        Returns:
            How the event ended
        """
        success = await self._dismiss_approvals(
            context, f"Unapproved by @{commenter} via chatops", "chatops"
        )
        _count_command("unapprove", success)
        return _dismissal(
            {"chatops.result": "unapproved" if success else "unapprove_failed"}, success
        )

    async def _approve_pr(
        self,
        context: EventContext,
        comment: str,
        trigger_type: str,
        *,
        head_sha: str | None,
        skip_existing_check: bool = False,
    ) -> bool:
        """Approve a PR and track metrics.

        Checks for existing active approvals first to avoid duplicate reviews.
        Two replicas handling the ``opened`` and ``labeled`` events of one new
        pull request can both pass that check, so after a successful approval
        the reviews are read again and every Stampbot approval of the same head
        except the newest is dismissed. Approving twice and dismissing one is
        preferred to deferring, which could miss an approval when the other
        event never arrives.

        Args:
            context: Pull request to approve
            comment: Approval comment
            trigger_type: What triggered the approval (label, chatops)
            head_sha: Evaluated PR head SHA, required to submit an approval
            skip_existing_check: Whether to skip duplicate active approval detection

        Returns:
            True if successful (or already approved)
        """
        with create_span(
            "webhook.approve_pr",
            {
                "github.repo": context.repo_full_name,
                "github.pr_number": context.pr_number,
                "approval.trigger_type": trigger_type,
            },
        ) as span:
            if not head_sha:
                logger.warning(
                    "Missing head SHA for PR #%d in %s", context.pr_number, context.repo_full_name
                )
                pr_approvals_total.labels(trigger_type=trigger_type, status="failure").inc()
                errors_total.labels(error_type="approval_failed").inc()
                add_span_attributes(span, {"approval.result": "missing_head"})
                set_span_error(span, ValueError("Missing pull request head SHA"))
                return False

            if not skip_existing_check and await self._already_approved(span, context, head_sha):
                return True

            start_time = time.time()
            success = await run_in_threadpool(
                github_client.approve_pr, *context.target, comment, head_sha=head_sha
            )
            pr_approval_duration_seconds.observe(time.time() - start_time)

            status = "success" if success else "failure"
            pr_approvals_total.labels(trigger_type=trigger_type, status=status).inc()
            if success:
                # Another replica may have approved the same head in the same
                # second. Keep the newest approval: GitHub counts only a
                # reviewer's latest review, so dismissing it would leave the
                # pull request unapproved. The outcome of this cleanup never
                # changes the result of the approval that was posted.
                await self._dismiss_approvals(
                    context,
                    "Duplicate Stampbot approval",
                    "duplicate",
                    head_sha=head_sha,
                    keep_newest=True,
                )
            else:
                errors_total.labels(error_type="approval_failed").inc()

            add_span_attributes(span, {"approval.result": status})
            set_span_ok(span)
            return success

    async def _already_approved(
        self, span: Span | None, context: EventContext, head_sha: str
    ) -> bool:
        """Check for an active approval of the head, recording it on the span.

        Args:
            span: Active ``webhook.approve_pr`` span (None if tracing disabled)
            context: Pull request to check
            head_sha: Evaluated PR head SHA

        Returns:
            True when Stampbot doesn't need to approve again.
        """
        reviews = await run_in_threadpool(github_client.find_bot_approval_reviews, *context.target)
        if reviews is None:
            # Unknown state. A duplicate is recoverable; a missed approval is
            # not, so approve and let the cleanup sort it out.
            logger.warning(
                "Could not read reviews for PR #%d in %s; approving without a check",
                context.pr_number,
                context.repo_full_name,
                extra=context.log_fields,
            )
            return False
        existing_approvals = self._active_approvals_for_head(reviews, head_sha)
        if not existing_approvals:
            return False
        logger.info(
            "PR #%d in %s already has active approval for current head, skipping",
            context.pr_number,
            context.repo_full_name,
            extra={**context.log_fields, "existing_review_ids": existing_approvals},
        )
        add_span_attributes(
            span,
            {
                "approval.result": "already_approved",
                "approval.existing_reviews": len(existing_approvals),
            },
        )
        set_span_ok(span)
        return True

    async def _dismiss_approvals(
        self,
        context: EventContext,
        message: str,
        trigger_type: str,
        *,
        head_sha: str | None = None,
        keep_newest: bool = False,
    ) -> bool:
        """Dismiss active Stampbot approvals on a PR.

        Args:
            context: Pull request whose approvals to dismiss
            message: Dismissal message
            trigger_type: What triggered the dismissal (label_removed, chatops, duplicate)
            head_sha: Only approvals covering this head are dismissed. None means every
                active approval.
            keep_newest: Leave the newest matching approval in place, which turns the
                call into duplicate cleanup.

        Returns:
            True if every selected approval was dismissed, or none needed dismissal.
        """
        with create_span(
            "webhook.dismiss_approvals",
            {
                "github.repo": context.repo_full_name,
                "github.pr_number": context.pr_number,
                "dismissal.trigger_type": trigger_type,
            },
        ) as span:
            start_time = time.time()
            try:
                review_ids = await self._approvals_to_dismiss(context, head_sha, keep_newest)
                add_span_attributes(span, {"dismissal.reviews_found": len(review_ids)})
                success = True
                for review_id in review_ids:
                    dismissed = await run_in_threadpool(
                        github_client.dismiss_approval, *context.target, review_id, message
                    )
                    success = success and dismissed
            except Exception as e:
                pr_dismissals_total.labels(trigger_type=trigger_type, status="failure").inc()
                error = _sanitize_error(e)
                logger.error(
                    "Error dismissing approvals: %s",
                    error,
                    extra={**context.log_fields, "error": error},
                )
                errors_total.labels(error_type="dismiss_failed").inc()
                set_span_error(span, e)
                return False
            finally:
                pr_dismissal_duration_seconds.observe(time.time() - start_time)

            if review_ids:
                status = "success" if success else "failure"
                pr_dismissals_total.labels(trigger_type=trigger_type, status=status).inc()
            else:
                status = "no_reviews"
                logger.debug(
                    "No Stampbot approvals to dismiss on PR #%d",
                    context.pr_number,
                    extra=context.log_fields,
                )
            add_span_attributes(span, {"dismissal.result": status})
            set_span_ok(span)
            return success

    async def _approvals_to_dismiss(
        self, context: EventContext, head_sha: str | None, keep_newest: bool
    ) -> list[int]:
        """List the active approvals that a dismissal covers.

        Args:
            context: Pull request whose approvals to list
            head_sha: Head the approvals must cover, or None for every approval
            keep_newest: Leave out the newest approval, for duplicate cleanup

        Returns:
            Review IDs, oldest first.

        Raises:
            RuntimeError: If GitHub can't list the reviews.
        """
        reviews = await run_in_threadpool(github_client.find_bot_approval_reviews, *context.target)
        if reviews is None:
            # Nothing can be dismissed without the list, and the failure has to
            # reach the metric operators watch.
            raise RuntimeError("Stampbot reviews could not be listed")
        if keep_newest:
            # Duplicate cleanup only touches approvals proven to be of this
            # head, and leaves the newest of them in place.
            return self._active_approvals_for_head(reviews, head_sha, proven_only=True)[:-1]
        return self._active_approvals_for_head(reviews, head_sha)


# Global handler instance
webhook_handler = WebhookHandler()
