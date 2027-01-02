# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Resolve repository policy and check active approver membership."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from cachetools import TTLCache
from fastapi.concurrency import run_in_threadpool
from opentelemetry.trace import Span

from stampbot.config import (
    DEFAULTS_INVALID,
    REPO_CONFIG_DEFAULTS,
    RedactedConfigError,
    RepoConfig,
)
from stampbot.github_client import github_client
from stampbot.logger import get_logger
from stampbot.metrics import repo_config_loads_total
from stampbot.telemetry import add_span_attributes, create_span, set_span_error, set_span_ok

if TYPE_CHECKING:
    from stampbot.principals import PrincipalSet
    from stampbot.review_requests import EventContext


logger = get_logger(__name__)

POLICY_FILE = "stampbot.toml"
# Upper bound on the entries one replica keeps in each policy cache.
POLICY_CACHE_SIZE = 1024


async def is_allowed_approver(
    actors: PrincipalSet, login: str | None, context: EventContext
) -> bool:
    """Check the actor requesting the review against the effective policy.

    Args:
        actors: Effective allowed_approvers list.
        login: Verified event sender, or None for an incomplete identity.
        context: Pull request the actor wants reviewed.

    Returns:
        True for an unrestricted policy, a listed login or a verified member.
    """
    if not actors:
        return True
    if not login or not login.isascii():
        return False
    if actors.has_login(login):
        return True
    if not actors.teams or context.owner_type != "Organization" or not context.owner_login:
        return False
    lookup = await run_in_threadpool(
        github_client.check_team_membership,
        context.installation_id,
        context.owner_login,
        login,
        actors.team_slugs(),
    )
    return not lookup.missing and actors.has_any_team(lookup.member_of)


@dataclass(frozen=True)
class _OwnPolicy:
    """Result of looking for a policy file in the event's own repository.

    Attributes:
        policy: The repository's policy, or None when it has no file.
    """

    policy: RepoConfig | None


class RepoPolicyResolver:
    """Find the policy that applies to a repository and remember valid results.

    Lookup order is the repository's own ``stampbot.toml`` on its default
    branch, then the owner organization's ``.github`` repository, then the
    service-wide defaults.

    Two caches hold valid results for ``cache_seconds``. One remembers each
    repository's own policy, or that it has none. The other remembers what
    repositories without one fall back to, so an organization's ``.github``
    repository is read once for all of them. They stay separate so that no
    entry is built from another cached entry, which would let a policy outlive
    ``cache_seconds``.

    Invalid policy and read failures are never cached, so a corrected file
    applies on the next event. The resolver is only used from the event loop,
    so the caches need no lock.
    """

    def __init__(self, cache_seconds: int) -> None:
        """Create a resolver.

        Args:
            cache_seconds: Seconds to keep a valid result. Zero disables caching.
        """
        # A TTL of zero expires each entry as it's stored.
        # Keyed by installation, repository, and default branch.
        self._own: TTLCache[tuple[int, str, str], _OwnPolicy] = TTLCache(
            maxsize=POLICY_CACHE_SIZE, ttl=cache_seconds
        )
        # Keyed by installation, owner, and the fallback repository, if any.
        self._fallback: TTLCache[tuple[int, str | None, str | None], RepoConfig] = TTLCache(
            maxsize=POLICY_CACHE_SIZE, ttl=cache_seconds
        )

    async def get(self, context: EventContext) -> RepoConfig:
        """Return the effective policy for a repository.

        Args:
            context: Event whose repository needs a policy.

        Returns:
            RepoConfig instance. ``config_error`` is set when automation must stop.
        """
        own_key = (context.installation_id, context.repo_full_name, context.default_branch)
        fallback_repo = _fallback_repository(context)
        fallback_key = (context.installation_id, context.owner_login, fallback_repo)

        known = self._own.get(own_key)
        if known:
            cached = known.policy or self._fallback.get(fallback_key)
            if cached:
                repo_config_loads_total.labels(status="cached").inc()
                return cached

        with create_span(
            "webhook.get_repo_config",
            {"github.repo": context.repo_full_name, "github.ref": context.default_branch},
        ) as span:
            try:
                if not known:
                    own = await self._read(span, context, context.repo_full_name)
                    if own:
                        if not own.config_error:
                            self._own[own_key] = _OwnPolicy(own)
                        return own

                fallback = self._fallback.get(fallback_key)
                if fallback:
                    repo_config_loads_total.labels(status="cached").inc()
                    add_span_attributes(span, {"config.result": "cached"})
                    set_span_ok(span)
                else:
                    fallback = await self._load_fallback(span, context, fallback_repo)
                    if fallback.config_error:
                        return fallback
                    self._fallback[fallback_key] = fallback
                if not known:
                    self._own[own_key] = _OwnPolicy(None)
                return fallback

            except Exception as e:
                repo_config_loads_total.labels(status="error").inc()
                logger.warning(
                    "Error loading config from %s: %s, disabling automation",
                    context.repo_full_name,
                    e,
                    extra={"repo": context.repo_full_name, "error": str(e)},
                )
                add_span_attributes(span, {"config.result": "error"})
                set_span_error(span, e)
                return RepoConfig.fail_closed(
                    "Unable to load Stampbot configuration; automation is disabled"
                )

    async def _load_fallback(
        self, span: Span | None, context: EventContext, fallback_repo: str | None
    ) -> RepoConfig:
        """Load the policy for a repository that has none of its own.

        Args:
            span: Active tracing span (None if tracing disabled)
            context: Event whose repository needs a policy.
            fallback_repo: The organization's ``.github`` repository, if it applies.

        Returns:
            The organization's policy, or the service-wide defaults.
        """
        organization = await self._read(span, context, fallback_repo) if fallback_repo else None
        return organization or self._service_defaults(span, context, fallback_repo)

    async def _read(
        self, span: Span | None, context: EventContext, source_repo: str
    ) -> RepoConfig | None:
        """Read and parse one repository's policy file.

        Args:
            span: Active tracing span (None if tracing disabled)
            context: Event whose repository needs a policy.
            source_repo: Repository to read: the event's own, or the
                organization's ``.github``, which may not exist.

        Returns:
            The policy, with ``config_error`` set when the file is invalid, or
            None when there is no file.
        """
        is_own = source_repo == context.repo_full_name
        content = await run_in_threadpool(
            github_client.get_repo_file,
            context.installation_id,
            source_repo,
            POLICY_FILE,
            context.default_branch if is_own else None,
            missing_repository_is_optional=not is_own,
        )
        if not content:
            return None
        where = f"stampbot.toml in {source_repo}"
        return self._parse(
            span,
            content,
            where=where if is_own else f"the organization policy ({where})",
            source_repo=source_repo,
            owner_login=context.owner_login,
            owner_type=context.owner_type,
        )

    @staticmethod
    def _service_defaults(
        span: Span | None, context: EventContext, org_repo_full_name: str | None
    ) -> RepoConfig:
        """Return the service-wide defaults for a repository without a policy file.

        Args:
            span: Active tracing span (None if tracing disabled)
            context: Event whose repository needs a policy.
            org_repo_full_name: Fallback repository that was checked, if any.

        Returns:
            RepoConfig instance (fail-closed with config_error on invalid defaults)
        """
        repo_full_name = context.repo_full_name
        repo_config = RepoConfig.default_or_config_error()
        if not repo_config.config_error:
            try:
                repo_config.check_team_owner(context.owner_login, context.owner_type)
            except ValueError as e:
                repo_config = RepoConfig.fail_closed(str(e), detail=_detail(e))
        if repo_config.config_error:
            repo_config_loads_total.labels(status="error").inc()
            logger.warning(
                "Invalid service default configuration for %s: %s",
                repo_full_name,
                repo_config.config_error_detail,
                extra={"repo": repo_full_name, "error": repo_config.config_error_detail},
            )
            add_span_attributes(
                span,
                {
                    "config.result": "error",
                    "config.error": repo_config.config_error_detail,
                    "config.source_repo": "service_defaults",
                },
            )
            set_span_error(span, ValueError(repo_config.config_error))
            return repo_config

        repo_config_loads_total.labels(status="default").inc()
        _warn_about_author_filter(repo_config, context.owner_type)
        logger.info(
            "No stampbot.toml found in %s%s, using defaults",
            repo_full_name,
            f" or {org_repo_full_name}" if org_repo_full_name else "",
            extra={"repo": repo_full_name, "org_repo": org_repo_full_name},
        )
        add_span_attributes(span, {"config.result": "default"})
        set_span_ok(span)
        return repo_config

    @staticmethod
    def _parse(
        span: Span | None,
        toml_content: str,
        *,
        where: str,
        source_repo: str,
        owner_login: str | None,
        owner_type: str | None,
    ) -> RepoConfig:
        """Parse policy content with metrics and tracing.

        Args:
            span: Active tracing span (None if tracing disabled)
            toml_content: Raw TOML content
            where: Plain description of the policy file, used in messages
            source_repo: Repository name where the policy was found
            owner_login: Owner of the repository the event came from
            owner_type: Owner account type (Organization or User)

        Returns:
            RepoConfig instance (fail-closed with config_error on invalid content)
        """
        try:
            try:
                repo_config = RepoConfig.from_toml(toml_content)
            except ValueError as e:
                # A policy file inherits every key it leaves out, so the error
                # may come from the service defaults. Parse the file again over
                # the built-in defaults, which are always valid: if it still
                # fails, the file is wrong; if not, an inherited default is.
                try:
                    RepoConfig.from_toml(toml_content, defaults=REPO_CONFIG_DEFAULTS)
                except ValueError as file_error:
                    raise ValueError(f"Stampbot can't use {where}: {file_error}") from e
                logger.warning(
                    "Invalid service default configuration for %s: %s",
                    source_repo,
                    e,
                    extra={"repo": source_repo, "error": str(e)},
                )
                raise RedactedConfigError(DEFAULTS_INVALID, detail=str(e)) from e
            if not repo_config.author_filter_from_defaults:
                repo_config.author_filter_source = where
            if not repo_config.approver_filter_from_defaults:
                repo_config.approver_filter_source = where
            repo_config.check_team_owner(owner_login, owner_type)
        except ValueError as e:
            repo_config_loads_total.labels(status="error").inc()
            add_span_attributes(
                span,
                {
                    "config.result": "error",
                    "config.error": _detail(e),
                    "config.source_repo": source_repo,
                },
            )
            set_span_error(span, e)
            if isinstance(e, RedactedConfigError):
                logger.warning(
                    "Invalid service default configuration for %s: %s",
                    source_repo,
                    e.detail,
                    extra={"repo": source_repo, "error": e.detail},
                )
            return RepoConfig.fail_closed(str(e), detail=_detail(e))

        repo_config_loads_total.labels(status="found").inc()
        _warn_about_author_filter(repo_config, owner_type)
        add_span_attributes(span, {"config.result": "found", "config.source_repo": source_repo})
        set_span_ok(span)
        return repo_config


def _fallback_repository(context: EventContext) -> str | None:
    """Name the repository whose policy applies when the event's has none.

    Args:
        context: Event whose repository needs a policy.

    Returns:
        The organization's ``.github`` repository, or None when the owner isn't
        an organization or the event came from that repository.
    """
    if context.owner_type != "Organization" or not context.owner_login:
        return None
    repository = f"{context.owner_login}/.github"
    return None if repository == context.repo_full_name else repository


def _warn_about_author_filter(repo_config: RepoConfig, owner_type: str | None) -> None:
    """Log what a repository owner should change in the author filter.

    Args:
        repo_config: Parsed policy.
        owner_type: Repository owner account type (Organization or User).
    """
    source = repo_config.author_filter_source
    for setting in repo_config.deprecated_settings:
        logger.warning(
            "%s uses the deprecated %s setting. Move its entries to allowed_authors.",
            source,
            setting,
            extra={"config_source": source, "setting": setting},
        )
    if owner_type == "User" and repo_config.allowed_authors.teams:
        teams = ", ".join(team.display() for team in repo_config.allowed_authors.teams)
        logger.warning(
            "%s lists teams (%s), but GitHub doesn't support teams on personal accounts, "
            "so Stampbot ignores them. List people by login instead.",
            source,
            teams,
            extra={"config_source": source, "teams": teams},
        )


def _detail(error: ValueError) -> str:
    """Return the full text of a policy error, for operator logs.

    Args:
        error: Error raised while loading policy.

    Returns:
        The unredacted detail when the error carries one, else its message.
    """
    return error.detail if isinstance(error, RedactedConfigError) else str(error)
