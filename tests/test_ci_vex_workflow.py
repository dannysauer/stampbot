"""Check what the scheduled security scan can reach and what it publishes."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/ci.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
SCAN = JOBS["scheduled-security-scan"]
PROPOSE = JOBS["scheduled-security-pull-request"]
ISSUES = JOBS["scheduled-security-issues"]


def _step(job, action):
    [step] = [step for step in job["steps"] if step.get("uses", "").startswith(f"{action}@")]
    return step


def _named(job, start):
    [step] = [step for step in job["steps"] if step.get("name", "").startswith(start)]
    return step


def test_only_the_assessment_sees_the_api_key():
    """Test the Anthropic key reaches one step, which is the tool."""
    with_key = [
        (name, step)
        for name, job in JOBS.items()
        for step in job["steps"]
        if "ANTHROPIC_API_KEY" in str(step)
    ]
    [(job, step)] = with_key
    assert job == "scheduled-security-scan"
    assert step["env"] == {"ANTHROPIC_API_KEY": "${{ secrets.ANTHROPIC_API_KEY }}"}
    assert "vex-triage assess trivy-results.json .openvex.json" in step["run"]
    assert "ANTHROPIC_API_KEY" not in str(SCAN.get("env"))


def test_the_scan_job_cannot_write():
    """Test the job that reads outside text holds a read-only token."""
    assert set(SCAN["permissions"].values()) == {"read"}
    assert ISSUES["permissions"] == {"issues": "write"}


def test_the_app_key_and_the_tool_run_on_different_machines():
    """Test packages the tool installs never share a runner with the app's key."""
    assert "secrets.AUTOMATION_SECRET" not in str(SCAN)
    assert "AUTOMATION_SECRET" in str(PROPOSE)
    installs = ("uv ", "mise", "pip", "vex-triage assess")
    assert not any(word in str(step) for step in PROPOSE["steps"] for word in installs)


def test_the_pull_request_holds_only_the_vex_document():
    """Test the scan's other files stay out of the pull request."""
    assert PROPOSE["if"] == "needs.scheduled-security-scan.outputs.changed == 'true'"
    pull_request = _step(PROPOSE, "peter-evans/create-pull-request")["with"]
    assert pull_request["add-paths"] == ".openvex.json"
    # CI doesn't run on a pull request opened with the workflow's own token.
    assert "app-token" in pull_request["token"]
    # The next scan reads this branch to see what's already proposed.
    assert pull_request["branch"] == _named(SCAN, "Read the open")["env"]["VEX_BRANCH"]


def test_a_newer_vex_document_on_main_is_not_overwritten():
    """Test the update stops when main changed the document since the scan."""
    update = _named(PROPOSE, "Update the VEX document")
    assert update["env"] == {
        "SCANNED_COMMIT": "${{ needs.scheduled-security-scan.outputs.commit }}"
    }
    assert update["run"].startswith('git diff --exit-code "$SCANNED_COMMIT" HEAD -- .openvex.json')
    assert SCAN["outputs"]["commit"] == "${{ steps.checkout.outputs.commit }}"
    # The comparison needs the scanned commit, which may not be the newest.
    assert _step(PROPOSE, "actions/checkout")["with"]["fetch-depth"] == 0


def test_each_reported_issue_is_opened_from_its_file():
    """Test the issue job runs once per issue, and not at all without one."""
    # It doesn't wait for the pull request, so a failure there can't hide a finding.
    assert ISSUES["needs"] == ["scheduled-security-scan"]
    assert ISSUES["if"] == "needs.scheduled-security-scan.outputs.issues != '[]'"
    assert ISSUES["strategy"]["matrix"]["issue"] == (
        "${{ fromJSON(needs.scheduled-security-scan.outputs.issues) }}"
    )
    # One failure must not cancel the issues still waiting.
    assert ISSUES["strategy"]["fail-fast"] is False
    issue = _step(ISSUES, "peter-evans/create-issue-from-file")["with"]
    # The scan skips a finding only when an issue with this label names it.
    assert issue["labels"] == "security"


def test_the_results_reach_the_jobs_that_publish_them():
    """Test both jobs download what the scan uploads, whenever either one runs."""
    upload = _named(SCAN, "Save the results")
    assert upload["if"] == (
        "steps.triage.outputs.changed == 'true' || steps.triage.outputs.issues != '[]'"
    )
    for job in (PROPOSE, ISSUES):
        assert _step(job, "actions/download-artifact")["with"]["name"] == upload["with"]["name"]
    for output in ("changed", "issues"):
        assert SCAN["outputs"][output] == f"${{{{ steps.triage.outputs.{output} }}}}"


def test_a_failed_issue_lookup_stops_the_scan():
    """Test a failed request can't pass for "no open issues" and open duplicates."""
    # Without a named shell, GitHub runs bash without pipefail.
    assert _named(SCAN, "Read the open")["shell"] == "bash"
