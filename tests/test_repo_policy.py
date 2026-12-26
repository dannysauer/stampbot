"""Tests for which GitHub requests a policy lookup makes and what it remembers."""

from __future__ import annotations

import base64
from unittest.mock import patch

import pytest
from cachetools import TTLCache
from github import Github
from github.GithubException import GithubException
from prometheus_client import REGISTRY

from stampbot.github_client import GitHubAppClient
from stampbot.repo_policy import RepoPolicyResolver
from stampbot.review_requests import EventContext

API = "https://api.github.com"
FILE = "contents/stampbot.toml"
NOT_FOUND = GithubException(404, {"message": "Not Found"}, None)


class FakeGitHub:
    """Answer PyGithub's requests from a table and record each one.

    Attributes:
        answers: Response by path after ``/repos/``: a file's text, a JSON
            value, or an exception. A path that isn't listed is a 404.
        requests: Paths requested so far.
    """

    def __init__(self) -> None:
        """Start with repositories that exist and have no policy file."""
        self.answers: dict[str, object] = {}
        self.requests: list[str] = []
        for name in ("acme/widgets", "acme/gadgets"):
            self.answers[f"{name}/contents/"] = []
        self.answers["acme/.github"] = {"full_name": "acme/.github"}

    def respond(self, _verb, url, *_args, **_kwargs):
        """Stand in for ``Requester.requestJsonAndCheck``."""
        path = url.removeprefix(API).removeprefix("/repos/")
        self.requests.append(path)
        answer = self.answers.get(path, NOT_FOUND)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            answer = {
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(answer.encode()).decode(),
            }
        return {}, answer

    def take(self) -> list[str]:
        """Return the requests made since the last call."""
        taken, self.requests = self.requests, []
        return taken


@pytest.fixture
def github():
    """Connect the policy resolver to a fake GitHub through real client code."""
    fake = FakeGitHub()
    app = GitHubAppClient()
    with (
        patch.object(app, "_get_installation_client", return_value=Github(lazy=True)),
        patch("github.Requester.Requester.requestJsonAndCheck", side_effect=fake.respond),
        patch("stampbot.repo_policy.github_client", app),
    ):
        yield fake


def context(repo: str = "acme/widgets", *, owner_type: str = "Organization", installation: int = 1):
    """Build an event context for a repository."""
    return EventContext(
        installation_id=installation,
        repo_full_name=repo,
        pr_number=1,
        owner_login=repo.split("/")[0],
        owner_type=owner_type,
    )


def loads(status: str) -> float:
    """Return how many policy lookups ended with a status."""
    return REGISTRY.get_sample_value("stampbot_repo_config_loads_total", {"status": status}) or 0.0


async def test_organization_without_a_policy_costs_four_requests_then_two(github):
    """Test only the first repository in an organization pays for the fallback."""
    resolver = RepoPolicyResolver(300)

    first = await resolver.get(context())
    first_requests = github.take()
    cached_before = loads("cached")
    second = await resolver.get(context("acme/gadgets"))
    second_requests = github.take()
    assert loads("cached") == cached_before + 1
    await resolver.get(context())
    await resolver.get(context("acme/gadgets"))

    assert first.config_error is None
    assert second is first
    assert first_requests == [
        f"acme/widgets/{FILE}",
        "acme/widgets/contents/",
        f"acme/.github/{FILE}",
        "acme/.github",
    ]
    assert second_requests == [f"acme/gadgets/{FILE}", "acme/gadgets/contents/"]
    assert github.take() == []


async def test_organization_policy_is_shared_between_its_repositories(github):
    """Test one read of the organization's file serves every repository in it."""
    github.answers[f"acme/.github/{FILE}"] = 'approval_labels = ["org"]'
    resolver = RepoPolicyResolver(300)

    policies = [await resolver.get(context(repo)) for repo in ("acme/widgets", "acme/gadgets")]

    assert [policy.approval_labels for policy in policies] == [["org"], ["org"]]
    assert github.take().count(f"acme/.github/{FILE}") == 1


async def test_repository_policy_wins_over_a_cached_organization_policy(github):
    """Test the organization's entry never replaces a repository's own file."""
    github.answers[f"acme/.github/{FILE}"] = 'approval_labels = ["org"]'
    github.answers[f"acme/gadgets/{FILE}"] = 'approval_labels = ["own"]'
    resolver = RepoPolicyResolver(300)

    await resolver.get(context())

    assert (await resolver.get(context("acme/gadgets"))).approval_labels == ["own"]


async def test_installations_and_owners_do_not_share_a_fallback(github):
    """Test one organization's policy never reaches another installation or owner."""
    github.answers[f"acme/.github/{FILE}"] = 'approval_labels = ["org"]'
    github.answers["other/widgets/contents/"] = []
    resolver = RepoPolicyResolver(300)
    await resolver.get(context())
    github.take()

    await resolver.get(context(installation=2))
    other = await resolver.get(context("other/widgets"))

    assert f"acme/.github/{FILE}" in github.take()
    assert other.approval_labels != ["org"]


async def test_cached_policy_is_never_older_than_the_cache_lifetime(github):
    """Test stacking the two caches doesn't let an edited policy live twice as long."""
    now = 0.0
    github.answers[f"acme/.github/{FILE}"] = 'approval_labels = ["old"]'
    resolver = RepoPolicyResolver(300)
    resolver._own = TTLCache(maxsize=8, ttl=300, timer=lambda: now)
    resolver._fallback = TTLCache(maxsize=8, ttl=300, timer=lambda: now)

    await resolver.get(context())
    github.answers[f"acme/.github/{FILE}"] = 'approval_labels = ["new"]'
    now = 299.0
    # This caches gadgets while the organization's entry is almost expired.
    assert (await resolver.get(context("acme/gadgets"))).approval_labels == ["old"]
    now = 301.0

    assert (await resolver.get(context("acme/gadgets"))).approval_labels == ["new"]


async def test_reloading_the_fallback_does_not_hide_a_new_policy_file_for_longer(github):
    """Test "this repository has no file" expires on time when the fallback reloads."""
    now = 0.0
    resolver = RepoPolicyResolver(300)
    resolver._own = TTLCache(maxsize=8, ttl=300, timer=lambda: now)
    resolver._fallback = TTLCache(maxsize=8, ttl=300, timer=lambda: now)

    await resolver.get(context("acme/gadgets"))
    now = 299.0
    await resolver.get(context())
    github.answers[f"acme/widgets/{FILE}"] = 'approval_labels = ["own"]'
    now = 598.0
    # This reloads the expired fallback without asking about widgets again.
    assert (await resolver.get(context())).approval_labels != ["own"]
    now = 600.0

    assert (await resolver.get(context())).approval_labels == ["own"]


@pytest.mark.parametrize(
    "failure",
    [
        GithubException(403, {"message": "Forbidden"}, None),
        GithubException(500, {"message": "Error"}, None),
        TimeoutError("GitHub read timed out"),
    ],
)
async def test_unreadable_organization_repository_fails_closed(github, failure):
    """Test an unconfirmed fallback stops automation and isn't remembered."""
    healthy = github.answers["acme/.github"]
    github.answers["acme/.github"] = failure
    resolver = RepoPolicyResolver(300)

    assert (await resolver.get(context())).config_error

    github.answers["acme/.github"] = healthy
    assert (await resolver.get(context())).config_error is None


async def test_missing_organization_repository_uses_defaults(github):
    """Test an organization without a .github repository falls to service defaults."""
    del github.answers["acme/.github"]

    policy = await RepoPolicyResolver(300).get(context())

    assert policy.config_error is None


async def test_invalid_organization_policy_is_not_cached(github):
    """Test a corrected organization file applies on the next event."""
    github.answers[f"acme/.github/{FILE}"] = "reapprove = 3"
    resolver = RepoPolicyResolver(300)
    assert (await resolver.get(context())).config_error

    github.answers[f"acme/.github/{FILE}"] = 'approval_labels = ["fixed"]'

    assert (await resolver.get(context())).approval_labels == ["fixed"]


@pytest.mark.parametrize(
    "event",
    [context("octocat/app", owner_type="User"), context("acme/.github")],
    ids=["personal account", "the fallback repository itself"],
)
async def test_no_fallback_read_without_an_organization_repository(github, event):
    """Test lookups that have no organization fallback read one repository."""
    github.answers[f"{event.repo_full_name}/contents/"] = []

    assert (await RepoPolicyResolver(300).get(event)).config_error is None

    assert github.take() == [f"{event.repo_full_name}/{FILE}", f"{event.repo_full_name}/contents/"]


async def test_zero_lifetime_disables_both_caches(github):
    """Test every event reads GitHub again when caching is off."""
    resolver = RepoPolicyResolver(0)

    for _ in range(2):
        await resolver.get(context())
        assert len(github.take()) == 4
