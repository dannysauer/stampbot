"""Check when CI runs mutation testing and publishes its report."""

import re
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
FILTERS = yaml.safe_load((ROOT / ".github/mutation-paths.yml").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("changed", "runs"),
    [
        (["stampbot/main.py"], True),
        (["tests/test_main.py"], True),
        (["tests/fixtures/pr_labeled_autoapprove.json"], True),
        (["poetry.lock"], True),
        (["pyproject.toml"], True),
        (["cosmic-ray.toml"], True),
        (["docs/reference.md", "stampbot/config.py"], True),
        (["ROADMAP.md", "docs/architecture.md", "docs/security-requirements.md"], False),
        (["charts/stampbot/values.yaml", ".github/workflows/ci.yml"], False),
        (["docs/stampbot/tests/pyproject.toml"], False),
    ],
)
def test_only_mutation_inputs_start_a_run(changed, runs):
    """Test the path decision for code, tests, dependencies, settings, and docs."""
    # fnmatch's * crosses directories, which is what ** means in these patterns.
    assert any(fnmatch(path, glob) for path in changed for glob in FILTERS["mutation"]) is runs


def test_every_filtered_path_exists():
    """Test a renamed input can't silently stop mutation runs."""
    assert all((ROOT / glob.removesuffix("/**")).exists() for glob in FILTERS["mutation"])


def test_scope_job_decides_for_pushes_and_the_label():
    """Test a push follows the filter while a labeled pull request always runs."""
    scope = JOBS["mutation-scope"]
    label = "contains(github.event.pull_request.labels.*.name, 'do_mutants')"
    assert scope["if"] == f"github.event_name == 'push' || {label}"
    assert scope["permissions"] == {"contents": "read"}
    assert scope["outputs"]["run"] == (
        "${{ github.event_name == 'pull_request' || steps.paths.outputs.mutation == 'true' }}"
    )
    [paths] = [step for step in scope["steps"] if step.get("id") == "paths"]
    assert re.fullmatch(r"dorny/paths-filter@[a-f0-9]{40}", paths["uses"])
    assert paths["with"]["filters"] == ".github/mutation-paths.yml"


def test_mutation_run_replaces_an_older_one_on_the_same_ref():
    """Test two quick pushes don't leave two runs, and a skipped one cancels nothing."""
    job = JOBS["mutation-test"]
    assert job["needs"] == ["mutation-scope"]
    assert job["if"] == "needs.mutation-scope.outputs.run == 'true'"
    # The group has to be on the job. On the workflow, a docs push would cancel
    # the run that a code push started.
    assert job["concurrency"] == {
        "group": "mutation-${{ github.ref }}",
        "cancel-in-progress": True,
    }


def test_reports_are_published_only_after_a_mutation_run():
    """Test a skipped run leaves the published reports alone.

    GitHub skips a job whose dependency was skipped, unless its condition calls a
    status function.
    """
    job = JOBS["deploy-reports"]
    assert "mutation-test" in job["needs"]
    assert not re.search(r"\b(always|cancelled|failure|success)\(", job["if"])
