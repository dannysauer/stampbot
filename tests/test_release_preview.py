"""Keep the PR forecast aligned with the release planner and isolated from publishing."""

import importlib
import json
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).parents[1]


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / ".github" / "scripts"))
    return importlib.import_module("release_preview")


@pytest.mark.parametrize("module", ["webhook_handler", "review_requests", "chatops"])
def test_squash_loses_breaking_subject_but_keeps_unreleased_work(
    script: ModuleType, module: str
) -> None:
    summary = script.preview(
        "fix: update policy",
        "v2.3.0",
        [script.planner.Commit("feat: add option")],
        [script.planner.Commit("fix(policy)!: change default")],
        False,
        ["stampbot/config.py", f"stampbot/{module}.py", "docs/reference.md"],
    )
    assert "| Squash (PR title and commit bodies) | minor → `v2.4.0` | Publish |" in summary
    assert "| Rebase (individual commits) | major → `v3.0.0` | Publish |" in summary
    for flag in (
        "Repository policy",
        "Webhooks",
        "Documented interfaces",
        "No squash breaking marker",
        "Squash loses a breaking marker",
        "Merge method changes the forecast",
    ):
        assert flag in summary


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        ("feat!: adjust config", "", "major → `v1.0.0`"),
        ("fix: adjust config", "Details\n\nBREAKING CHANGE: remove option", "major → `v1.0.0`"),
        ("fix: adjust config", "", "patch → `v0.0.1`"),
        ("chore!: adjust config", "", "No release"),
    ],
)
def test_preview_preserves_release_triggers(
    script: ModuleType, title: str, body: str, expected: str
) -> None:
    summary = script.preview(title, None, [], [script.planner.Commit(title, body)], False, [])
    assert summary.count(f"| {expected} |") == 2
    assert ("needs a `fix` or `feat`" in summary) == (expected == "No release")
    assert "Merge method changes" not in summary


def test_chart_only_and_untrusted_metadata(script: ModuleType) -> None:
    text = "UNTRUSTED | [text](https://example.invalid)\n::warning::example"
    summary = script.preview(
        f"docs: {text}",
        "v1.2.3",
        [],
        [script.planner.Commit("docs: update chart", text)],
        True,
        [f"charts/{text}"],
    )
    assert summary.count("| No release | Publish |") == 2
    assert "Review compatibility** for Helm chart" in summary
    assert "UNTRUSTED" not in summary
    assert "::warning::" not in summary


def test_event_uses_merge_tree_but_excludes_merge_subject(
    script: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = tmp_path / "event.json"
    output = tmp_path / "summary"
    event.write_text(
        json.dumps(
            {
                "pull_request": {
                    "base": {"sha": "base"},
                    "head": {"sha": "tip"},
                    "title": "fix: use option",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(output))

    def git(*args: str) -> str:
        return {
            ("rev-list", "--parents", "-1", "HEAD"): "merge base tip\n",
            ("tag", "--list", "v*"): "v2.0.0\n",
            ("tag", "--list", "chart-v*"): "chart-v1.0.0\n",
            ("tag", "--merged", "HEAD", "--list", "chart-v*"): "chart-v1.0.0\n",
            ("tag", "--merged", "HEAD^1"): "chart-v1.0.0\nv2.0.0\n",
            ("log", "refs/tags/v2.0.0..HEAD^1", "--format=%x1e%s%x1f%b"): "\x1echore: clean\x1f",
            ("log", "HEAD^1..HEAD^2", "--format=%x1e%s%x1f%b"): "\x1efeat: option\x1f",
            ("diff", "--name-only", "refs/tags/chart-v1.0.0..HEAD", "--", "charts/"): "",
            ("diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD"): "settings.toml\0",
        }[args]

    monkeypatch.setattr(script.planner, "git", git)
    script.main()
    summary = output.read_text(encoding="utf-8")
    assert "1 unreleased commit on main" in summary
    assert "patch → `v2.0.1`" in summary
    assert "minor → `v2.1.0`" in summary
    assert "Repository policy" in summary


def test_preview_workflow_is_read_only() -> None:
    workflow = (ROOT / ".github/workflows/release-preview.yml").read_text(encoding="utf-8")
    assert "pull_request:" in workflow and "edited" in workflow
    assert "pull_request_target" not in workflow
    assert "permissions:\n  contents: read" in workflow
    assert "persist-credentials: false" in workflow
    assert "fetch-depth: 0" in workflow
    assert "run: python3 .github/scripts/release_preview.py" in workflow
    assert "write" not in workflow and "secrets." not in workflow
