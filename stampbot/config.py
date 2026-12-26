# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Configuration management using dynaconf."""

from __future__ import annotations

from dataclasses import InitVar, dataclass, field
from typing import Any

import regex  # type: ignore[import-untyped]
import toml
from dynaconf import Dynaconf  # type: ignore[import-untyped]

from stampbot.principals import MAX_PRINCIPALS, PrincipalSet, parse_principals

# GitHub currently limits pull request titles to 256 characters. Keep a local
# bound because webhook JSON is still untrusted input. Repository patterns are
# bounded separately so a policy cannot multiply matching work without limit.
MAX_PR_TITLE_LENGTH = 256
MAX_TITLE_PATTERN_COUNT = 20
MAX_TITLE_PATTERN_LENGTH = 256
TITLE_PATTERN_TIMEOUT_SECONDS = 0.01

# Each missing approval label can require a separate GitHub API lookup.
MAX_LABEL_COUNT = 100

# Default values for repo configuration
# These can be overridden in settings.toml or per-repo stampbot.toml
REPO_CONFIG_DEFAULTS: dict[str, Any] = {
    "approval_labels": ["autoapprove", "stamp"],
    "auto_approve_on_label": True,
    "reapprove": False,
    "chatops_enabled": True,
    "chatops_required_permission": "maintain",
    "approve_commands": ["approve", "stamp"],
    "unapprove_commands": ["unapprove", "unstamp"],
    # Optional filters - if empty, no filtering is applied
    # PR must have at least one of these labels to be eligible for auto-approval
    "required_labels": [],
    # PR title must match at least one of these regex patterns to be eligible
    "required_title_patterns": [],
    # PR author must be one of these logins or a member of one of these teams.
    # CODEOWNERS syntax: "renovate[bot]", "@octocat", or "@org/team-slug".
    "allowed_authors": [],
    # Who may request a review by applying an approval label or using ChatOps.
    "allowed_approvers": [],
    # Deprecated aliases of allowed_authors: logins only, and teams only.
    "allowed_users": [],
    "allowed_teams": [],
}
# Where policy came from when no repository or organization file supplied it.
SERVICE_DEFAULTS_SOURCE = "Stampbot's service-wide defaults"
# What a repository owner can do about a problem in the service-wide defaults.
OPERATOR_DEFAULTS_FIX = (
    "Only your Stampbot operator can change the service-wide defaults, so ask them to "
    "fix it, or set allowed_authors in this repository's stampbot.toml to replace it."
)
# What repository users see when the service-wide defaults are invalid. The
# details go to the operator's logs instead, because they can name settings,
# such as default teams, that only the operator should see.
DEFAULTS_INVALID = (
    "Stampbot's service-wide defaults are invalid, so Stampbot is turned off for this "
    "repository. Only your Stampbot operator can fix them, and Stampbot's logs have "
    "the details."
)


class RedactedConfigError(ValueError):
    """A configuration error whose message hides details from repository users.

    Attributes:
        detail: Full error for operator logs.
    """

    def __init__(self, message: str, detail: str) -> None:
        """Store the redacted message and the full detail.

        Args:
            message: Text safe to show repository users.
            detail: Full error for operator logs.
        """
        super().__init__(message)
        self.detail = detail


# Ineligibility reason when the pull request author fails the author filter.
AUTHOR_NOT_ALLOWED = "PR author is not in allowed_authors"

# Settings that together make up the pull request author filter. A policy file
# that sets any of them replaces all of them from the service defaults.
AUTHOR_FILTER_KEYS = ("allowed_authors", "allowed_users", "allowed_teams")
REPO_PERMISSION_LEVELS = ["none", "read", "triage", "write", "maintain", "admin"]

# App-level settings from environment variables and settings files
# Dynaconf automatically reads from:
# - Environment variables with STAMPBOT_ prefix
# - settings.toml, .secrets.toml in the project root
# - .env file
settings = Dynaconf(
    envvar_prefix="STAMPBOT",
    settings_files=["settings.toml", ".secrets.toml"],
    environments=False,  # We don't use [development]/[production] sections
    load_dotenv=True,
)


def is_configured() -> bool:
    """Check if all required GitHub App credentials are configured.

    Returns:
        True if app_id, private_key, and webhook_secret are all set.
    """
    return all(
        [
            settings.get("app_id"),
            settings.get("private_key"),
            settings.get("webhook_secret"),
        ]
    )


DEFAULT_REPO_CONFIG_CACHE_SECONDS = 300


def repo_config_cache_seconds() -> int:
    """Return how long a repository's parsed policy stays cached, in seconds.

    Returns:
        A non-negative integer. Zero disables the cache.

    Raises:
        ValueError: If ``repo_config_cache_seconds`` is not a non-negative integer.
    """
    raw = settings.get("repo_config_cache_seconds", DEFAULT_REPO_CONFIG_CACHE_SECONDS)
    # Dynaconf parses environment values, so ``false`` arrives as a bool and
    # ``1.9`` as a float. Neither is an integer setting, and int() would accept
    # both silently.
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        raise ValueError(f"repo_config_cache_seconds must be an integer, got {raw!r}")
    try:
        seconds = int(raw)
    except (TypeError, ValueError) as error:
        raise ValueError(f"repo_config_cache_seconds must be an integer, got {raw!r}") from error
    if seconds < 0:
        raise ValueError(f"repo_config_cache_seconds must be 0 or greater, got {raw!r}")
    return seconds


def get_setting(key: str, default: Any = None) -> Any:
    """Get a setting value with a default fallback.

    Args:
        key: Setting key (case-insensitive)
        default: Default value if not set

    Returns:
        Setting value or default
    """
    return settings.get(key, default)


@dataclass
class RepoConfig:
    """Validated policy for one repository.

    The constructor takes raw settings, one argument per ``stampbot.toml`` key,
    and validates them. ``REPO_CONFIG_DEFAULTS`` holds the default for each key.

    A config with ``config_error`` set exists only to report the problem. It
    must never decide an approval or a dismissal: handlers return as soon as
    they see the error, before they read a policy setting. Only
    :meth:`fail_closed` creates one.

    Attributes:
        approval_labels: Labels that trigger auto-approval.
        auto_approve_on_label: Whether to auto-approve when a label is added.
        reapprove: Whether to re-approve when new commits are pushed.
        chatops_enabled: Whether ChatOps commands are enabled.
        chatops_required_permission: Minimum repository permission for ChatOps
            commands.
        approve_commands: Commands that trigger approval.
        unapprove_commands: Commands that dismiss approval.
        required_labels: Labels required for auto-approval eligibility (any match).
        required_title_patterns: Regex patterns for the PR title (any match).
        allowed_authors: Pull request authors allowed for label approval (any
            match). The constructor takes logins and ``@org/team`` entries.
        allowed_approvers: Logins and teams allowed to request label approvals
            or to issue approval and dismissal commands.
        allowed_users: Deprecated constructor argument that adds logins to
            ``allowed_authors``.
        allowed_teams: Deprecated constructor argument that adds teams to
            ``allowed_authors``. Bare slugs mean the repository owner's
            organization.
        config_error: Error that repository users may see, when the policy is
            unusable.
        config_error_detail: Full error for operator logs. ``config_error`` may
            be a redacted summary of it.
        deprecated_settings: Deprecated settings in use.
        author_filter_from_defaults: Whether the author filter came from the
            service defaults rather than a policy file.
        author_filter_source: Where the author filter came from, for messages.
        approver_filter_from_defaults: Whether the approver filter came from the
            service defaults rather than a policy file.
        approver_filter_source: Where the approver filter came from, for messages.
    """

    approval_labels: list[str]
    auto_approve_on_label: bool
    reapprove: bool
    chatops_enabled: bool
    chatops_required_permission: str
    approve_commands: list[str]
    unapprove_commands: list[str]
    required_labels: list[str] = field(default_factory=list)
    required_title_patterns: list[str] = field(default_factory=list)
    allowed_authors: PrincipalSet = field(default_factory=PrincipalSet)
    allowed_approvers: PrincipalSet = field(default_factory=PrincipalSet)
    allowed_users: InitVar[list[str] | None] = None
    allowed_teams: InitVar[list[str] | None] = None
    config_error: str | None = None
    config_error_detail: str | None = None
    deprecated_settings: tuple[str, ...] = field(default=(), init=False)
    author_filter_from_defaults: bool = field(default=False, init=False)
    author_filter_source: str = field(default=SERVICE_DEFAULTS_SOURCE, init=False)
    approver_filter_from_defaults: bool = field(default=False, init=False)
    approver_filter_source: str = field(default=SERVICE_DEFAULTS_SOURCE, init=False)
    _compiled_title_patterns: list[Any] = field(init=False, repr=False, compare=False)

    def __post_init__(self, allowed_users: object, allowed_teams: object) -> None:
        """Validate the raw settings and store them parsed.

        Args:
            allowed_users: Deprecated ``allowed_users`` setting, or None.
            allowed_teams: Deprecated ``allowed_teams`` setting, or None.

        Raises:
            ValueError: If a setting is invalid.
        """
        self.approval_labels = self._validate_string_list(
            self.approval_labels, "approval_labels", maximum=MAX_LABEL_COUNT
        )
        for setting in ("auto_approve_on_label", "reapprove", "chatops_enabled"):
            self._validate_bool(getattr(self, setting), setting)
        self._validate_required_permission(self.chatops_required_permission)
        self.approve_commands = self._validate_string_list(
            self.approve_commands, "approve_commands"
        )
        self.unapprove_commands = self._validate_string_list(
            self.unapprove_commands, "unapprove_commands"
        )
        self.required_labels = self._validate_string_list(
            [] if self.required_labels is None else self.required_labels,
            "required_labels",
            maximum=MAX_LABEL_COUNT,
        )
        title_patterns = (
            [] if self.required_title_patterns is None else self.required_title_patterns
        )
        self._compiled_title_patterns = self._compile_title_patterns(title_patterns)
        self.required_title_patterns = list(title_patterns)
        self.allowed_authors, self.deprecated_settings = self._parse_author_filter(
            self.allowed_authors, allowed_users, allowed_teams
        )
        self.allowed_approvers = self._parse_principals(self.allowed_approvers, "allowed_approvers")
        if self.config_error_detail is None:
            self.config_error_detail = self.config_error

    @staticmethod
    def _parse_principals(value: object, setting: str, **options: bool) -> PrincipalSet:
        """Parse a login and team list, accepting an unset or already parsed one.

        Args:
            value: Raw setting, None, or a parsed set.
            setting: Setting name used in errors.
            **options: Passed to :func:`~stampbot.principals.parse_principals`.

        Returns:
            The parsed entries.

        Raises:
            ValueError: If the value isn't a list of valid entries.
        """
        if isinstance(value, PrincipalSet):
            return value
        return parse_principals([] if value is None else value, setting, **options)

    @classmethod
    def _parse_author_filter(
        cls,
        allowed_authors: object,
        allowed_users: object,
        allowed_teams: object,
    ) -> tuple[PrincipalSet, tuple[str, ...]]:
        """Merge the author filter and its deprecated aliases into one set.

        Args:
            allowed_authors: ``allowed_authors`` setting.
            allowed_users: Deprecated ``allowed_users`` setting, or None.
            allowed_teams: Deprecated ``allowed_teams`` setting, or None.

        Returns:
            The merged entries and the names of deprecated settings in use.

        Raises:
            ValueError: If a setting is invalid or the merged list is too long.
        """
        authors = cls._parse_principals(allowed_authors, "allowed_authors")
        users = cls._parse_principals(allowed_users, "allowed_users", allow_teams=False)
        teams = cls._parse_principals(allowed_teams, "allowed_teams", bare_name_is_team=True)
        merged = authors.union(users).union(teams)
        if len(merged) > MAX_PRINCIPALS:
            raise ValueError(
                f"allowed_authors, allowed_users, and allowed_teams contain too many "
                f"entries together (maximum: {MAX_PRINCIPALS})"
            )
        deprecated = tuple(
            name
            for name, entries in (("allowed_users", users), ("allowed_teams", teams))
            if entries
        )
        return merged, deprecated

    def check_team_owner(self, owner_login: str | None, owner_type: str | None = None) -> None:
        """Reject author and approver teams outside the repository owner's organization.

        A repository owned by a personal account skips the check: GitHub has no
        teams there, so Stampbot ignores team entries and says so instead.

        Args:
            owner_login: Repository owner login.
            owner_type: Repository owner account type (Organization or User).

        Raises:
            ValueError: If a team names another organization.
        """
        if owner_type == "User":
            return
        try:
            self.allowed_approvers.check_team_owner(owner_login, self.approver_filter_source)
        except ValueError as error:
            if self.approver_filter_from_defaults:
                raise RedactedConfigError(DEFAULTS_INVALID, detail=str(error)) from error
            raise
        try:
            self.allowed_authors.check_team_owner(owner_login, self.author_filter_source)
        except ValueError as error:
            if self.author_filter_from_defaults:
                # Repository contributors see this error, so don't name the
                # operator's default teams.
                raise RedactedConfigError(
                    f"A team in {SERVICE_DEFAULTS_SOURCE} belongs to an organization other "
                    f"than this repository's owner, {owner_login or 'unknown'!r}, so "
                    f"Stampbot can't check it. {OPERATOR_DEFAULTS_FIX}",
                    detail=str(error),
                ) from error
            raise

    @staticmethod
    def _validate_bool(value: object, setting: str) -> None:
        """Require a boolean without coercing strings or integers.

        Args:
            value: Parsed application or repository setting.
            setting: Setting name used in the validation error.

        Raises:
            ValueError: If the setting is not a boolean.
        """
        if not isinstance(value, bool):
            raise ValueError(f"{setting} must be a boolean")

    @staticmethod
    def _validate_string_list(
        values: object, setting: str, *, maximum: int | None = None
    ) -> list[str]:
        """Require a list containing only strings, optionally bounded in size.

        Args:
            values: Parsed application or repository setting.
            setting: Setting name used in the validation error.
            maximum: Maximum number of entries, if set.

        Returns:
            A detached copy of the validated list.

        Raises:
            ValueError: If the setting is not a list of strings or exceeds the limit.
        """
        if not isinstance(values, list):
            raise ValueError(f"{setting} must be a list of strings")
        if maximum is not None and len(values) > maximum:
            raise ValueError(f"{setting} contains too many entries (maximum: {maximum})")
        if any(not isinstance(value, str) for value in values):
            raise ValueError(f"{setting} must contain only strings")
        if any(not value.strip() for value in values):
            raise ValueError(f"{setting} must not contain blank entries")
        return list(values)

    @staticmethod
    def _validate_required_permission(permission: object) -> None:
        """Require the ChatOps permission threshold to be a supported value.

        Args:
            permission: Parsed application or repository setting.

        Raises:
            ValueError: If the permission is not one of GitHub's repository levels.
        """
        if not isinstance(permission, str) or permission not in REPO_PERMISSION_LEVELS:
            raise ValueError(
                "Invalid chatops_required_permission: "
                f"{permission}. "
                f"Valid values: {', '.join(REPO_PERMISSION_LEVELS)}"
            )

    @staticmethod
    def _compile_title_patterns(patterns: list[str]) -> list[Any]:
        """Validate and compile bounded pull request title patterns.

        Args:
            patterns: Configured title patterns.

        Returns:
            Patterns compiled in Python ``re`` compatibility mode.

        Raises:
            ValueError: If the pattern list, an item, or a pattern is invalid.
        """
        if not isinstance(patterns, list):
            raise ValueError("required_title_patterns must be a list of strings")
        if len(patterns) > MAX_TITLE_PATTERN_COUNT:
            raise ValueError(
                "required_title_patterns contains too many patterns "
                f"(maximum: {MAX_TITLE_PATTERN_COUNT})"
            )

        compiled_patterns = []
        for pattern in patterns:
            if not isinstance(pattern, str):
                raise ValueError("required_title_patterns must contain only strings")
            if len(pattern) > MAX_TITLE_PATTERN_LENGTH:
                raise ValueError(
                    "required_title_patterns contains a pattern longer than "
                    f"{MAX_TITLE_PATTERN_LENGTH} characters"
                )
            try:
                compiled_patterns.append(regex.compile(pattern, regex.VERSION0))
            except (regex.error, OverflowError) as e:
                raise ValueError(f"Invalid regex pattern '{pattern}': {e}") from e

        return compiled_patterns

    @classmethod
    def fail_closed(cls, message: str, detail: str | None = None) -> RepoConfig:
        """Return a valid config object that cannot authorize automation.

        This fallback deliberately uses code-defined values rather than
        application settings. The attached config error causes webhook
        handlers to stop before evaluating any of the policy fields.

        Args:
            message: Configuration error that caused the fallback.
            detail: Fuller error for operator logs, when ``message`` is redacted.

        Returns:
            Structurally valid built-in configuration with config_error set.
        """
        return cls(
            **REPO_CONFIG_DEFAULTS,
            config_error=message or "Invalid configuration",
            config_error_detail=detail or None,
        )

    def is_pr_eligible(
        self,
        pr_labels: list[str],
        pr_title: str,
        pr_author: str,
        author_team_slugs: list[str] | None = None,
    ) -> tuple[bool, str | None]:
        """Check if a PR is eligible for auto-approval based on filters.

        All configured filters must pass (AND logic between filter types).
        Within each filter, any match is sufficient (OR logic).

        Args:
            pr_labels: List of label names on the PR
            pr_title: PR title
            pr_author: PR author's login
            author_team_slugs: List of team slugs the author belongs to (for team filter)

        Returns:
            Tuple of (is_eligible, reason_if_not_eligible)
        """
        # Check required labels filter
        if self.required_labels:
            if not any(label in self.required_labels for label in pr_labels):
                return (
                    False,
                    f"PR missing required label (one of: {', '.join(self.required_labels)})",
                )

        # Check required title patterns filter
        if self._compiled_title_patterns:
            if not isinstance(pr_title, str):
                return False, "PR title is not valid text"
            if len(pr_title) > MAX_PR_TITLE_LENGTH:
                return (
                    False,
                    f"PR title exceeds the {MAX_PR_TITLE_LENGTH}-character safety limit",
                )

            for pattern in self._compiled_title_patterns:
                try:
                    if pattern.search(
                        pr_title,
                        timeout=TITLE_PATTERN_TIMEOUT_SECONDS,
                        concurrent=True,
                    ):
                        break
                except TimeoutError:
                    timeout_ms = int(TITLE_PATTERN_TIMEOUT_SECONDS * 1000)
                    return (
                        False,
                        "PR title pattern evaluation could not complete within "
                        f"the {timeout_ms} ms safety limit",
                    )
                except regex.error:
                    return False, "PR title pattern evaluation failed safely"
            else:
                return False, "PR title does not match any required pattern"

        # Check the pull request author filter (if configured)
        if self.allowed_authors:
            if self.allowed_authors.has_login(pr_author):
                return True, None
            if author_team_slugs and self.allowed_authors.has_any_team(author_team_slugs):
                return True, None
            return False, AUTHOR_NOT_ALLOWED

        return True, None

    def needs_team_check(self, pr_author: str) -> bool:
        """Check if team membership verification is needed for this author.

        Args:
            pr_author: PR author's login

        Returns:
            True if teams are listed and the author isn't listed directly.
        """
        if not self.allowed_authors.teams:
            return False
        return not self.allowed_authors.has_login(pr_author)

    @classmethod
    def _get_defaults(cls) -> dict[str, Any]:
        """Get default repo config values.

        Checks settings.toml for overrides, falls back to REPO_CONFIG_DEFAULTS.

        Returns:
            Dictionary of default configuration values.
        """
        defaults = REPO_CONFIG_DEFAULTS.copy()

        # Allow overriding defaults via settings.toml [defaults] section
        if settings.get("defaults"):
            settings_defaults = settings.defaults
            for key in defaults:
                if hasattr(settings_defaults, key):
                    defaults[key] = getattr(settings_defaults, key)

        return defaults

    @classmethod
    def from_toml(cls, toml_content: str, defaults: dict[str, Any] | None = None) -> RepoConfig:
        """Parse TOML content and merge with app defaults.

        Uses dynaconf to properly merge repo-specific settings with
        the app-level defaults, allowing repos to override only
        the settings they need to change.

        Args:
            toml_content: Raw TOML content from repo's stampbot.toml
            defaults: Values for keys the file leaves out. Uses the service
                defaults when omitted.

        Returns:
            RepoConfig with merged settings
        """
        # Start with defaults
        defaults = cls._get_defaults() if defaults is None else dict(defaults)

        # Parse the repo-specific TOML
        repo_settings: dict[str, Any] = {}
        if toml_content:
            try:
                repo_settings = toml.loads(toml_content)
            except Exception as e:
                raise ValueError(f"Invalid TOML content: {e}") from e

        # Merge: repo settings override defaults. The author filter keys act as
        # one setting, so a file that sets any of them drops all three defaults.
        author_filter_from_defaults = not any(key in repo_settings for key in AUTHOR_FILTER_KEYS)
        if not author_filter_from_defaults:
            defaults = {
                key: value for key, value in defaults.items() if key not in AUTHOR_FILTER_KEYS
            }
        merged = {**defaults, **repo_settings}

        # Keys that aren't settings are ignored.
        repo_config = cls(**{key: merged[key] for key in REPO_CONFIG_DEFAULTS if key in merged})
        repo_config.author_filter_from_defaults = author_filter_from_defaults
        repo_config.approver_filter_from_defaults = "allowed_approvers" not in repo_settings
        if not author_filter_from_defaults:
            # An empty deprecated key in a policy file still replaces the
            # default filter, so its presence counts as use.
            repo_config.deprecated_settings = tuple(
                key for key in ("allowed_users", "allowed_teams") if key in repo_settings
            )
        return repo_config

    @classmethod
    def default(cls) -> RepoConfig:
        """Return default configuration from app settings.

        Returns:
            RepoConfig using app-level defaults
        """
        repo_config = cls(**cls._get_defaults())
        repo_config.author_filter_from_defaults = True
        repo_config.approver_filter_from_defaults = True
        return repo_config

    @classmethod
    def default_or_config_error(cls) -> RepoConfig:
        """Return configured defaults, failing closed if they are invalid.

        Returns:
            Configured defaults, or a built-in config carrying config_error.
        """
        try:
            return cls.default()
        except ValueError as e:
            return cls.fail_closed(
                DEFAULTS_INVALID, detail=f"Invalid service default configuration: {e}"
            )
