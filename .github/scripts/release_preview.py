#!/usr/bin/env python3
"""Preview the release planner's decision for a pull request to main."""

from __future__ import annotations

import json
import os
from pathlib import Path

import release_plan as planner

# Only fixed labels go in the summary. Paths, commit messages and PR metadata
# are untrusted and may contain Markdown or workflow commands.
SURFACES = {
    "Repository policy and service settings": (
        "stampbot/config.py",
        "stampbot/repo_policy.py",
        "stampbot/principals.py",
        "settings.toml",
        "stampbot.toml.example",
    ),
    "Webhooks, ChatOps and GitHub permissions": (
        "stampbot/webhook_handler.py",
        "stampbot/review_requests.py",
        "stampbot/chatops.py",
        "stampbot/comment_limiter.py",
        "stampbot/github_client.py",
        "stampbot/github_contents.py",
        "stampbot/github_operation.py",
        "stampbot/http_protocol.py",
        "stampbot/manifest.py",
        "stampbot/main.py",
    ),
    "Metrics and tracing": ("stampbot/metrics.py", "stampbot/telemetry.py"),
    "Helm chart": ("charts/",),
    "Documented interfaces": (
        "docs/reference.md",
        "docs/repository-policy.md",
        "docs/service-settings.md",
    ),
}


def _row(method: str, plan: planner.ReleasePlan) -> str:
    app = f"{plan.bump_type} → `v{plan.version}`" if plan.should_release else "No release"
    chart = "Publish" if plan.should_release_chart else "No release"
    return f"| {method} | {app} | {chart} |"


def preview(
    title: str,
    app_tag: str | None,
    base: list[planner.Commit],
    commits: list[planner.Commit],
    chart_changed: bool,
    paths: list[str],
) -> str:
    """Compare the PR title plus commit bodies with the original commit series."""
    # The repository uses PR_TITLE and COMMIT_MESSAGES. A subject in the
    # bulleted commit list is no longer a subject for the release planner.
    squash = planner.Commit(title, "\n\n".join(commit.body for commit in commits))
    squashed = planner.make_release_plan([*base, squash], app_tag, chart_changed)
    rebased = planner.make_release_plan([*base, *commits], app_tag, chart_changed)
    marked = planner.BREAKING_SUBJECT.match(title) or planner.BREAKING_BODY.search(squash.body)
    surfaces = [
        label for label, prefixes in SURFACES.items() if any(p.startswith(prefixes) for p in paths)
    ]

    lines = [
        "## Release preview",
        "",
        f"Starting from {app_tag or 'no app tag'} with {len(base)} unreleased "
        f"{'commit' if len(base) == 1 else 'commits'} on main.",
        "",
        "| Merge method | Application | Helm chart |",
        "| --- | --- | --- |",
        _row("Squash (PR title and commit bodies)", squashed),
        _row("Rebase (individual commits)", rebased),
        "",
        "### Compatibility review",
        "",
    ]
    if surfaces:
        lines.append(f"- **Review compatibility** for {', '.join(surfaces)}.")
        if not marked:
            lines.append(
                "- **No squash breaking marker.** If consumers must adapt, use a "
                "`fix!:` or `feat!:` title and explain the migration."
            )
    else:
        lines.append("- No watched interface paths changed. Check behavior separately.")
    if marked:
        lines.append("- **Breaking marker** in the PR title or a commit body.")
        if not squashed.should_release:
            lines.append("- The release range needs a `fix` or `feat` to trigger an app release.")
    if any(planner.BREAKING_SUBJECT.match(c.subject) for c in commits) and not marked:
        lines.append("- **Squash loses a breaking marker** from an individual commit subject.")
    if squashed != rebased:
        lines.append("- **Merge method changes the forecast.** Confirm the final commit message.")
    lines.extend(
        [
            "",
            "The forecast includes unreleased work on main.",
            "New commits, tags or merge message edits can change it.",
            "Only the release workflow publishes.",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    """Use the checked-out PR merge tree for paths and its parents for history."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pr = event["pull_request"]
    parents = planner.git("rev-list", "--parents", "-1", "HEAD").split()[1:]
    if parents != [pr["base"]["sha"], pr["head"]["sha"]]:
        raise RuntimeError("Expected the pull request merge commit with its base and head parents")

    app_tag = planner.latest_version_tag(planner.strict_tags("v*", "v"))
    chart_tag = planner.latest_chart_tag()
    base_tags = set(planner.git("tag", "--merged", "HEAD^1").splitlines())
    if any(tag and tag not in base_tags for tag in (app_tag, chart_tag)):
        raise RuntimeError("Latest release tag is outside the PR base history. Update the branch.")

    base_range = f"refs/tags/{app_tag}..HEAD^1" if app_tag else "HEAD^1"
    summary = preview(
        pr["title"],
        app_tag,
        planner.read_commits(base_range),
        planner.read_commits("HEAD^1..HEAD^2"),
        planner.charts_changed_since(chart_tag),
        planner.git("diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD").split("\0"),
    )
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
        output.write(summary)


if __name__ == "__main__":
    main()
