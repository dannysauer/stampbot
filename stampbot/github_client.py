# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""GitHub API client for app authentication and operations."""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict
from urllib.parse import quote

from cachetools import TTLCache
from github import Auth, Github, GithubIntegration
from github.Commit import Commit
from github.GithubException import GithubException
from urllib3.util.retry import Retry

from stampbot.config import REPO_PERMISSION_LEVELS, is_configured, settings
from stampbot.github_contents import read_repo_file
from stampbot.github_operation import Operation
from stampbot.installation_auth import InstrumentedInstallationAuth
from stampbot.logger import get_logger
from stampbot.metrics import github_api_rate_limit_limit, github_api_rate_limit_remaining
from stampbot.redaction import redact_tokens
from stampbot.telemetry import add_span_attributes, create_span, set_span_error, set_span_ok

if TYPE_CHECKING:
    from github.AuthenticatedUser import AuthenticatedUser
    from github.NamedUser import NamedUser
    from github.Organization import Organization

# GitHub API configuration
GITHUB_API_TIMEOUT = 30  # seconds
GITHUB_API_RETRY_TOTAL = 3
GITHUB_API_RETRY_BACKOFF = 0.5  # exponential backoff factor
MAX_PRIVATE_KEY_SIZE = 64 * 1024

# Installation credentials hold a token that PyGithub refreshes shortly before
# GitHub expires it. Entries expire an hour after creation, which bounds memory
# for installations that disappear and rotates the token about once an hour.
# The size also bounds the installation_id label on the rate-limit gauges, which
# keeps those metrics inside the repository's low-cardinality rule.
INSTALLATION_AUTH_CACHE_SIZE = 100
INSTALLATION_AUTH_CACHE_TTL = 3600  # seconds
# The App slug only changes when an operator renames the App.
BOT_LOGIN_TTL = 3600  # seconds

logger = get_logger(__name__)


class BotReview(TypedDict):
    """Minimal review state needed for Stampbot approval decisions."""

    id: int
    state: str
    commit_id: str | None


def _sanitize_error(error: Exception) -> str:
    """Return an error's message with any GitHub token removed.

    Args:
        error: Exception to describe.

    Returns:
        Error message that is safe to log.
    """
    return redact_tokens(str(error))


def _build_retry() -> Retry:
    """Build the urllib3 retry policy shared by every GitHub client."""
    return Retry(
        total=GITHUB_API_RETRY_TOTAL,
        backoff_factor=GITHUB_API_RETRY_BACKOFF,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    )


@dataclass(frozen=True)
class TeamLookup:
    """Result of checking a user against listed teams.

    Attributes:
        member_of: Listed team slugs the user belongs to.
        missing: Listed team slugs GitHub couldn't find.
    """

    member_of: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


def _look_up_team(
    org: Organization,
    user: NamedUser | AuthenticatedUser,
    org_name: str,
    username: str,
    team_slug: str,
) -> TeamLookup:
    """Check one team, logging why it couldn't be checked.

    Args:
        org: Organization that owns the team.
        user: User to look for.
        org_name: Organization login, for log records.
        username: User login, for log records.
        team_slug: Team to check.

    Returns:
        The team under ``member_of`` when the user belongs to it, under
        ``missing`` when GitHub can't find it, and otherwise an empty result.
    """
    try:
        team = org.get_team_by_slug(team_slug)
    except GithubException as e:
        if e.status == 404:
            # GitHub also answers 404 when the App can't read organization
            # members, so the message covers both.
            logger.warning(
                "Team %s/%s doesn't exist or Stampbot can't read it",
                org_name,
                team_slug,
                extra={"org": org_name, "team": team_slug},
            )
            return TeamLookup(missing=(team_slug,))
        logger.warning(
            "Could not check team %s/%s: %s",
            org_name,
            team_slug,
            _sanitize_error(e),
            extra={"org": org_name, "team": team_slug, "username": username},
        )
        return TeamLookup()
    try:
        is_member = team.has_in_members(user)  # type: ignore[arg-type]
    except GithubException as e:
        logger.warning(
            "Could not check membership in team %s/%s: %s",
            org_name,
            team_slug,
            _sanitize_error(e),
            extra={"org": org_name, "team": team_slug, "username": username},
        )
        return TeamLookup()
    if not is_member:
        return TeamLookup()
    logger.debug(
        "User %s is a member of team %s",
        username,
        team_slug,
        extra={"org": org_name, "username": username, "team": team_slug},
    )
    return TeamLookup(member_of=(team_slug,))


class GitHubAppClient:
    """GitHub App client with installation token management."""

    def __init__(self) -> None:
        """Initialize GitHub App client (lazy initialization)."""
        self._auth: Auth.AppAuth | None = None
        self._integration: GithubIntegration | None = None
        self._initialized = False
        # First use from several webhook threads must build the App credentials once.
        self._init_lock = threading.Lock()
        # Installation credentials are shared across webhook threads. PyGithub
        # caches the installation token inside the Auth object and refreshes it
        # shortly before expiry, so sharing it removes the token exchange from
        # every GitHub operation. Github clients themselves are never shared: a
        # PyGithub Requester keeps the in-flight request on one connection
        # object, so two threads using one client can swap each other's requests.
        self._installation_auths: TTLCache[int, InstrumentedInstallationAuth] = TTLCache(
            maxsize=INSTALLATION_AUTH_CACHE_SIZE,
            ttl=INSTALLATION_AUTH_CACHE_TTL,
        )
        self._installation_auths_lock = threading.Lock()
        # Installations that currently own a rate-limit gauge label set.
        self._rate_limit_installations: set[str] = set()
        self._bot_login_value: tuple[str, float] | None = None  # (login, expires_at)
        self._bot_login_lock = threading.Lock()

    def _ensure_initialized(self) -> None:
        """Ensure client is initialized with credentials.

        Raises:
            RuntimeError: If GitHub App credentials are not configured.
        """
        if self._initialized:
            return

        with self._init_lock:
            if self._initialized:
                return

            if not is_configured():
                raise RuntimeError(
                    "GitHub App not configured. Visit /setup to create your GitHub App."
                )

            # is_configured() guarantees app_id is set, but check for type safety
            app_id = settings.app_id
            if app_id is None:
                raise RuntimeError("App ID not configured")

            private_key = self._load_private_key()
            self._auth = Auth.AppAuth(app_id, private_key)
            self._integration = GithubIntegration(
                auth=self._auth,
                timeout=GITHUB_API_TIMEOUT,
                retry=_build_retry(),
            )
            self._initialized = True

    @property
    def integration(self) -> GithubIntegration:
        """Get GitHub integration, initializing if needed.

        Returns:
            Configured GithubIntegration instance.

        Raises:
            RuntimeError: If GitHub App credentials are not configured.
        """
        self._ensure_initialized()
        assert self._integration is not None  # guaranteed by _ensure_initialized
        return self._integration

    def _load_private_key(self) -> str:
        """Load private key from settings or file.

        Returns:
            Private key contents as PEM string.

        Raises:
            RuntimeError: If private key is not configured.
            ValueError: If private key is not valid PEM format.
            OSError: If private key file cannot be read.
        """
        key: str | None = settings.private_key

        if key is None:
            raise RuntimeError("Private key not configured")

        # A non-PEM value is an operator-selected file path. It is not
        # request-controlled, so arbitrary relative and absolute paths are
        # intentional. Validate the opened target instead of pretending that
        # normalizing '..' segments creates a meaningful traversal boundary.
        if key.startswith("-----BEGIN"):
            pem_content = key
        else:
            try:
                with Path(key).expanduser().open(encoding="utf-8") as key_file:
                    file_metadata = os.fstat(key_file.fileno())
                    if not stat.S_ISREG(file_metadata.st_mode):
                        raise ValueError("Private key path must reference a regular file")
                    if file_metadata.st_size > MAX_PRIVATE_KEY_SIZE:
                        raise ValueError(f"Private key file exceeds {MAX_PRIVATE_KEY_SIZE} bytes")
                    pem_content = key_file.read(MAX_PRIVATE_KEY_SIZE + 1)
            except FileNotFoundError:
                raise ValueError("Invalid private key path: file does not exist") from None
            except OSError as e:
                logger.error("Failed to read private key file: %s", e)
                raise

        if len(pem_content.encode("utf-8")) > MAX_PRIVATE_KEY_SIZE:
            raise ValueError(f"Private key exceeds {MAX_PRIVATE_KEY_SIZE} bytes")

        # Validate a complete PEM private-key envelope. PyGithub performs the
        # cryptographic parsing when it creates AppAuth.
        pem_lines = pem_content.strip().splitlines()
        if len(pem_lines) < 3 or not pem_lines[0].startswith("-----BEGIN "):
            raise ValueError("Private key must be in PEM format")
        if not pem_lines[0].endswith("PRIVATE KEY-----"):
            raise ValueError("PEM value must contain a private key")
        expected_footer = pem_lines[0].replace("-----BEGIN ", "-----END ", 1)
        if pem_lines[-1] != expected_footer:
            raise ValueError("Private key PEM footer does not match its header")
        if not any(line.strip() for line in pem_lines[1:-1]):
            raise ValueError("Private key PEM body is empty")

        return pem_content

    def _new_client(self, installation_auth: Auth.AppInstallationAuth) -> Github:
        """Build a lazy client bound to installation credentials.

        Lazy clients build URLs for ``get_repo`` and ``get_pull`` without
        requesting the object, so each operation only pays for the requests it
        needs. Constructing the client also binds a requester to the
        credentials, which PyGithub requires before the token can be read.

        Args:
            installation_auth: Shared credentials for one installation.

        Returns:
            Github client instance with timeout and retry configured.
        """
        return Github(
            auth=installation_auth,
            timeout=GITHUB_API_TIMEOUT,
            retry=_build_retry(),
            lazy=True,
        )

    def _installation_auth(self, installation_id: int) -> InstrumentedInstallationAuth:
        """Return the shared credentials for an installation, creating them on first use.

        No network request happens here, so the cache lock is held only briefly.
        The token exchange happens when a caller reads ``token``, serialized per
        installation by the credentials themselves.

        Args:
            installation_id: GitHub App installation ID.

        Returns:
            Credentials whose token PyGithub exchanges on first read and
            refreshes before GitHub expires it.

        Raises:
            RuntimeError: If the GitHub App credentials are not configured.
        """
        with self._installation_auths_lock:
            installation_auth = self._installation_auths.get(installation_id)
            if installation_auth is None:
                # The App credentials must be loaded before an installation auth
                # can be derived from them.
                self._ensure_initialized()
                assert self._auth is not None  # guaranteed by _ensure_initialized
                installation_auth = InstrumentedInstallationAuth(self._auth, installation_id)
                self._installation_auths[installation_id] = installation_auth
                self._prune_rate_limit_metrics()
            return installation_auth

    def _prune_rate_limit_metrics(self) -> None:
        """Drop rate-limit gauge label sets for installations without live credentials.

        Prometheus keeps a child series for every label value ever set. Pruning
        whenever new credentials are created bounds the series count by the
        credential cache size, so installation churn cannot grow it without
        limit. Callers hold ``_installation_auths_lock``.
        """
        live = {str(installation_id) for installation_id in self._installation_auths}
        for stale in self._rate_limit_installations - live:
            # remove() is a no-op for a label set the gauge never held.
            github_api_rate_limit_remaining.remove(stale)
            github_api_rate_limit_limit.remove(stale)
        self._rate_limit_installations &= live

    def _get_installation_client(self, installation_id: int) -> Github:
        """Get an authenticated GitHub client for an installation.

        Every call builds a private lazy client on credentials shared per
        installation, so the token is reused while connection state stays
        private to the calling thread. Binding the client gives the credentials
        the requester PyGithub needs for an exchange. The token is then read
        here, before any repository request, so the first exchange or a due
        refresh happens now and an authentication failure never looks like a
        missing repository. A failed exchange leaves the credentials in place;
        the next read retries.

        Args:
            installation_id: GitHub App installation ID.

        Returns:
            Authenticated Github client instance with timeout and retry configured.

        Raises:
            github.GithubException: If token exchange fails.
        """
        installation_auth = self._installation_auth(installation_id)
        client = self._new_client(installation_auth)
        installation_auth.token  # noqa: B018
        return client

    def _update_rate_limit_metrics(self, client: Github, installation_id: int) -> None:
        """Update rate limit metrics from the client's last GitHub response.

        GitHub returns the installation's remaining quota in the
        ``x-ratelimit-*`` headers of every response, so this reads PyGithub's
        record of those headers instead of spending a request on
        ``GET /rate_limit``. The requester is read directly because
        ``Github.rate_limiting`` falls back to that request when no response
        has carried the headers yet.

        Args:
            client: Authenticated GitHub client.
            installation_id: GitHub App installation ID for metric labels.
        """
        try:
            remaining, limit = client.requester.rate_limiting
            if remaining < 0 or limit < 0:
                # PyGithub reports -1 until a response has carried the headers.
                return
            label = str(installation_id)
            github_api_rate_limit_remaining.labels(installation_id=label).set(remaining)
            github_api_rate_limit_limit.labels(installation_id=label).set(limit)
            with self._installation_auths_lock:
                self._rate_limit_installations.add(label)
        except Exception:
            # Don't fail operations due to rate limit metric errors
            pass

    def _bot_login(self) -> str:
        """Return the App's bot login, such as ``stampbot[bot]``.

        The slug is read through the JWT-authenticated App endpoint about once
        an hour, because installation tokens cannot call ``GET /user`` and the
        slug only changes when the App is renamed.

        Returns:
            Login GitHub attributes to reviews created by this App.
        """
        with self._bot_login_lock:
            now = time.monotonic()
            if self._bot_login_value is not None and self._bot_login_value[1] > now:
                return self._bot_login_value[0]
            login = f"{self.integration.get_app().slug}[bot]"
            self._bot_login_value = (login, now + BOT_LOGIN_TTL)
            return login

    @contextmanager
    def _operation(
        self,
        metric: str,
        span_name: str,
        installation_id: int,
        subject: dict[str, Any],
        *,
        span_attributes: dict[str, Any] | None = None,
        failure_log: Callable[..., Any] | None = None,
    ) -> Iterator[Operation]:
        """Trace, time, and count one GitHub API operation.

        With ``failure_log``, an exception is logged and swallowed, so set the
        method's failure value before the ``with`` block and return after it.
        Without it, the exception propagates and the method logs its own message.

        Args:
            metric: ``operation`` label for the GitHub API metrics.
            span_name: Name of the tracing span.
            installation_id: GitHub App installation ID.
            subject: What the operation acts on. Log records carry these fields,
                and the span carries them with a ``github.`` prefix.
            span_attributes: Further span attributes that log records don't need.
            failure_log: How to report a failure that the caller turns into a
                return value.

        Yields:
            The running operation, which authenticates on first use.
        """
        log_fields = {**subject, "installation_id": installation_id}
        attributes = {f"github.{name}": value for name, value in log_fields.items()}
        with create_span(span_name, attributes | (span_attributes or {})) as span:
            operation = Operation(
                metric, lambda: self._get_installation_client(installation_id), log_fields, span
            )
            try:
                yield operation
            except Exception as e:
                operation.finish("failure")
                set_span_error(span, e)
                if failure_log is None:
                    raise
                error = _sanitize_error(e)
                failure_log(error, extra={**log_fields, "error": error})
            else:
                if operation.finish("success"):
                    self._update_rate_limit_metrics(operation.client, installation_id)
                set_span_ok(span)

    def approve_pr(
        self,
        installation_id: int,
        repo_full_name: str,
        pr_number: int,
        comment: str = "Auto-approved by Stampbot",
        *,
        head_sha: str,
    ) -> bool:
        """Approve only the pull request head that Stampbot evaluated.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            pr_number: Pull request number
            comment: Review comment
            head_sha: Evaluated commit SHA, which must still match the PR head

        Returns:
            True if successful, False otherwise
        """
        approved = False
        with self._operation(
            "approve",
            "github.approve_pr",
            installation_id,
            {"repo": repo_full_name, "pr_number": pr_number},
            failure_log=partial(
                logger.error, "Failed to approve PR #%s in %s: %s", pr_number, repo_full_name
            ),
        ) as operation:
            pr = operation.get_pull(repo_full_name, pr_number)
            if not head_sha or pr.head.sha != head_sha:
                raise ValueError("Cannot approve a missing or changed pull request head")

            # PyGithub sends commit.sha as commit_id. Supply it directly so
            # a push after the check cannot move the review to another head.
            requester = operation.client.requester
            pr.create_review(
                commit=Commit(requester, attributes={"sha": head_sha}, completed=True),
                body=comment,
                event="APPROVE",
            )
            add_span_attributes(operation.span, {"github.result": "approved"})
            logger.info(
                "Approved PR #%s in %s", pr_number, repo_full_name, extra=operation.log_fields
            )
            approved = True
        return approved

    def get_pr_head_sha(
        self,
        installation_id: int,
        repo_full_name: str,
        pr_number: int,
    ) -> str | None:
        """Get the current head SHA for a pull request.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            pr_number: Pull request number

        Returns:
            Current pull request head SHA, or None on error.
        """
        head_sha: str | None = None
        with self._operation(
            "get_pull",
            "github.get_pr_head_sha",
            installation_id,
            {"repo": repo_full_name, "pr_number": pr_number},
            failure_log=partial(
                logger.error,
                "Failed to get head SHA for PR #%s in %s: %s",
                pr_number,
                repo_full_name,
            ),
        ) as operation:
            head_sha = operation.get_pull(repo_full_name, pr_number).head.sha
            add_span_attributes(operation.span, {"github.head_sha": head_sha})
        return head_sha

    def dismiss_approval(
        self,
        installation_id: int,
        repo_full_name: str,
        pr_number: int,
        review_id: int,
        message: str = "Approval dismissed by Stampbot",
    ) -> bool:
        """Dismiss a pull request approval.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            pr_number: Pull request number
            review_id: Review ID to dismiss
            message: Dismissal message

        Returns:
            True if successful, False otherwise
        """
        dismissed = False
        with self._operation(
            "dismiss",
            "github.dismiss_approval",
            installation_id,
            {"repo": repo_full_name, "pr_number": pr_number},
            span_attributes={"github.review_id": review_id},
            failure_log=partial(
                logger.error,
                "Failed to dismiss approval for PR #%s in %s: %s",
                pr_number,
                repo_full_name,
            ),
        ) as operation:
            pr = operation.get_pull(repo_full_name, pr_number)
            review = pr.get_review(review_id)
            try:
                review.dismiss(message)
            except GithubException as e:
                # GitHub answers 422 when a review is already dismissed,
                # which two replicas cleaning up the same duplicate reach on
                # purpose. 422 also covers other validation failures, so the
                # review's state is read back before treating it as done.
                if e.status != 422 or pr.get_review(review_id).state != "DISMISSED":
                    raise
                logger.info(
                    "Review %d on PR #%d in %s was already dismissed",
                    review_id,
                    pr_number,
                    repo_full_name,
                    extra={"repo": repo_full_name, "pr_number": pr_number, "review_id": review_id},
                )
            add_span_attributes(operation.span, {"github.result": "dismissed"})
            logger.info(
                "Dismissed approval for PR #%s in %s",
                pr_number,
                repo_full_name,
                extra={**operation.log_fields, "review_id": review_id},
            )
            dismissed = True
        return dismissed

    def get_repo_file(
        self,
        installation_id: int,
        repo_full_name: str,
        file_path: str,
        ref: str | None = None,
        *,
        missing_repository_is_optional: bool = False,
    ) -> str | None:
        """Get file content from repository.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            file_path: Path to file in repository
            ref: Git reference (branch, tag, commit). Defaults to default branch
            missing_repository_is_optional: Treat a repository-level 404 as not
                found. This is only for optional fallback repositories.

        Returns:
            File content as string, or None if not found
        """
        with self._operation(
            "get_file",
            "github.get_file",
            installation_id,
            {"repo": repo_full_name, "file_path": file_path},
            span_attributes={"github.ref": ref or "default"},
        ) as operation:
            try:
                content = read_repo_file(
                    operation,
                    repo_full_name,
                    file_path,
                    ref,
                    optional_repo=missing_repository_is_optional,
                )
            except Exception as e:
                operation.finish("error")
                add_span_attributes(operation.span, {"github.result": "error"})
                reason = (
                    f"status {e.status}" if isinstance(e, GithubException) else type(e).__name__
                )
                logger.warning(
                    "GitHub could not read %s from %s (%s)",
                    file_path,
                    repo_full_name,
                    reason,
                    extra=operation.log_fields,
                )
                raise
            if content is None:
                operation.finish("not_found")
            result = "not_found" if content is None else "found"
            add_span_attributes(operation.span, {"github.result": result})
            return content

    def find_bot_approval_reviews(
        self,
        installation_id: int,
        repo_full_name: str,
        pr_number: int,
    ) -> list[BotReview] | None:
        """Find approval review states created by this bot on a PR.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            pr_number: Pull request number

        Returns:
            Review state details for bot approval reviews, or None when GitHub
            could not be read. Callers decide what an unknown state means for
            them; an empty list always means "no Stampbot approvals".
        """
        bot_reviews: list[BotReview] | None = None
        with self._operation(
            "find_reviews",
            "github.find_bot_approval_reviews",
            installation_id,
            {"repo": repo_full_name, "pr_number": pr_number},
            failure_log=partial(
                logger.error,
                "Failed to find bot approval reviews for PR #%s in %s: %s",
                pr_number,
                repo_full_name,
            ),
        ) as operation:
            pr = operation.get_pull(repo_full_name, pr_number)
            bot_user = self._bot_login()
            bot_reviews = [
                {
                    "id": review.id,
                    "state": review.state,
                    "commit_id": getattr(review, "commit_id", None),
                }
                for review in pr.get_reviews()
                if review.user.login == bot_user and review.state in ("APPROVED", "DISMISSED")
            ]
            add_span_attributes(
                operation.span,
                {"github.reviews_found": len(bot_reviews), "github.bot_user": bot_user},
            )
        return bot_reviews

    def create_pr_review_comment(
        self,
        installation_id: int,
        repo_full_name: str,
        pr_number: int,
        message: str,
    ) -> bool:
        """Create a comment review on a pull request.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            pr_number: Pull request number
            message: Review comment body

        Returns:
            True if successful, False otherwise
        """
        posted = False
        with self._operation(
            "comment",
            "github.create_review_comment",
            installation_id,
            {"repo": repo_full_name, "pr_number": pr_number},
            failure_log=partial(
                logger.warning,
                "Failed to post config error review for PR #%d in %s: %s",
                pr_number,
                repo_full_name,
            ),
        ) as operation:
            pr = operation.get_pull(repo_full_name, pr_number)
            pr.create_review(body=message, event="COMMENT")
            add_span_attributes(operation.span, {"github.result": "commented"})
            logger.info(
                "Posted config error review on PR #%d in %s",
                pr_number,
                repo_full_name,
                extra=operation.log_fields,
            )
            posted = True
        return posted

    def create_issue_comment(
        self,
        installation_id: int,
        repo_full_name: str,
        issue_number: int,
        message: str,
    ) -> bool:
        """Create a comment on an issue or pull request.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            issue_number: Issue or pull request number
            message: Comment body

        Returns:
            True if successful, False otherwise
        """
        posted = False
        with self._operation(
            "issue_comment",
            "github.create_issue_comment",
            installation_id,
            {"repo": repo_full_name, "issue_number": issue_number},
            failure_log=partial(
                logger.warning,
                "Failed to post issue comment on #%d in %s: %s",
                issue_number,
                repo_full_name,
            ),
        ) as operation:
            issue = operation.client.get_repo(repo_full_name).get_issue(issue_number)
            issue.create_comment(message)
            add_span_attributes(operation.span, {"github.result": "commented"})
            logger.info(
                "Posted issue comment on #%d in %s",
                issue_number,
                repo_full_name,
                extra=operation.log_fields,
            )
            posted = True
        return posted

    def repo_has_label(
        self,
        installation_id: int,
        repo_full_name: str,
        label_name: str,
    ) -> bool | None:
        """Check whether a repository has a label.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            label_name: Label name to look up

        Returns:
            True if label exists, False if not found, None if unknown due to error
        """
        found = None
        with self._operation(
            "get_label",
            "github.get_label",
            installation_id,
            {"repo": repo_full_name, "label": label_name},
            failure_log=partial(
                logger.debug, "Could not verify label %s in %s: %s", label_name, repo_full_name
            ),
        ) as operation:
            try:
                # The lazy client defers the request until the label is read.
                operation.client.get_repo(repo_full_name).get_label(label_name).complete()
            except GithubException as e:
                if e.status != 404:
                    raise
                # GitHub answered the question, so the span is fine, but the
                # request still counts as a failed one.
                operation.finish("failure")
                found = False
            else:
                found = True
            add_span_attributes(operation.span, {"github.label_found": found})
        return found

    def user_has_permission(
        self,
        installation_id: int,
        repo_full_name: str,
        username: str,
        required_permission: str,
    ) -> bool:
        """Check whether a user has required access to a repository.

        Args:
            installation_id: GitHub App installation ID
            repo_full_name: Repository full name (owner/repo)
            username: GitHub username to check
            required_permission: Minimum required repository permission

        Returns:
            True if user meets or exceeds required permission, False otherwise
        """
        has_permission = False
        with self._operation(
            "get_permission",
            "github.get_collaborator_permission",
            installation_id,
            {"repo": repo_full_name, "username": username},
            span_attributes={"github.required_permission": required_permission},
            failure_log=partial(
                logger.warning,
                "Failed to check collaborator permission for %s in %s: %s",
                username,
                repo_full_name,
            ),
        ) as operation:
            repo = operation.client.get_repo(repo_full_name)
            _, access = repo.requester.requestJsonAndCheck(
                "GET", f"{repo.url}/collaborators/{quote(username, safe='')}/permission"
            )
            # GitHub maps maintain to write and triage to read in the legacy field.
            permission = access.get("role_name")
            if permission not in REPO_PERMISSION_LEVELS:
                permission = access["permission"]
            try:
                granted = REPO_PERMISSION_LEVELS.index(permission)
                required = REPO_PERMISSION_LEVELS.index(required_permission)
                has_permission = granted >= required
            except ValueError:
                pass  # An unknown level grants nothing.
            add_span_attributes(
                operation.span,
                {"github.permission": permission, "github.has_permission": has_permission},
            )
        return has_permission

    def check_team_membership(
        self,
        installation_id: int,
        org_name: str,
        username: str,
        team_slugs: list[str],
    ) -> TeamLookup:
        """Check whether a user belongs to any listed team.

        The lookup stops at the first match, because one match passes the
        author filter and each team costs two GitHub API calls. It also stops
        at the first team GitHub can't find, because a listed team that doesn't
        resolve means the policy is wrong, and Stampbot shouldn't approve
        around it.

        Args:
            installation_id: GitHub App installation ID
            org_name: Organization that owns every team in ``team_slugs``
            username: GitHub username to check
            team_slugs: Team slugs in ``org_name`` to check

        Returns:
            The first team the user belongs to, or the first team GitHub
            couldn't find. Both are empty when the user matches no team or the
            lookup fails.
        """
        lookup = TeamLookup()
        with self._operation(
            "get_user_teams",
            "github.check_team_membership",
            installation_id,
            {"org": org_name, "username": username},
            span_attributes={"github.teams_to_check": len(team_slugs)},
            failure_log=partial(
                logger.warning,
                "Failed to check team memberships for %s in %s: %s",
                username,
                org_name,
            ),
        ) as operation:
            org = operation.client.get_organization(org_name)
            user = operation.client.get_user(username)
            teams_checked = 0
            for team_slug in team_slugs:
                teams_checked += 1
                lookup = _look_up_team(org, user, org_name, username, team_slug)
                if lookup.member_of or lookup.missing:
                    break
            add_span_attributes(
                operation.span,
                {
                    "github.member_teams": len(lookup.member_of),
                    "github.missing_teams": len(lookup.missing),
                    "github.teams_checked": teams_checked,
                },
            )
        return lookup


# Global client instance
github_client = GitHubAppClient()
