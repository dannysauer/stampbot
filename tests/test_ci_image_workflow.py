"""Check the permission and image handoff contracts in CI."""

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/ci.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
PR_CHECKS = {
    "build-image": "Build Docker Image",
    "build-pr-image": "Build PR Image",
    "security-scan-pr": "Security Scan (PR)",
    "image-contents": "Image Contents",
}


def inputs(job: str, action: str) -> dict:
    """Get the inputs for one pinned action in a job."""
    [step] = [step for step in JOBS[job]["steps"] if step.get("uses", "").startswith(f"{action}@")]
    assert re.fullmatch(r"[\w/-]+@[a-f0-9]{40}", step["uses"])
    return step["with"]


def test_pr_image_checks_run_read_only() -> None:
    for job_id, name in PR_CHECKS.items():
        job = JOBS[job_id]
        assert job["name"] == name
        assert job["if"].startswith("github.event_name == 'pull_request' ||")
        assert job["permissions"] == {"contents": "read"}
        for step in job["steps"]:
            action = step.get("uses", "").partition("@")[0]
            assert action not in {"docker/login-action", "actions/github-script"}
            if action == "actions/checkout":
                assert step["with"]["persist-credentials"] is False

    build = inputs("build-image", "docker/build-push-action")
    assert build["push"] is False
    assert "cache-to" not in build and "cache-from" not in build
    assert JOBS["build-pr-image"]["needs"] == ["build-image"]


def test_pr_checks_use_one_local_archive() -> None:
    build = inputs("build-image", "docker/build-push-action")
    upload = inputs("build-image", "actions/upload-artifact")
    assert build["outputs"] == f"type=docker,dest={upload['path']}"
    assert upload["path"] == "${{ runner.temp }}/stampbot.tar"
    assert upload["if-no-files-found"] == "error"
    for job in ("build-pr-image", "security-scan-pr", "image-contents"):
        assert inputs(job, "actions/download-artifact") == {
            "name": upload["name"],
            "path": "${{ runner.temp }}/pr-image",
        }

    scanner = inputs("security-scan-pr", "aquasecurity/trivy-action")
    assert scanner["input"] == "${{ runner.temp }}/pr-image/stampbot.tar"
    assert "image-ref" not in scanner
    assert scanner["exit-code"] == "1"
    assert scanner["trivy-config"] == ".trivy-vex.yaml"
    verify = JOBS["build-pr-image"]["steps"][-1]
    assert "docker image inspect" in verify["run"]
    for job in ("build-pr-image", "image-contents"):
        assert any(
            'docker load --input "$RUNNER_TEMP/pr-image/stampbot.tar"' in step.get("run", "")
            for step in JOBS[job]["steps"]
        )
    checks = [s for s in JOBS["image-contents"]["steps"] if "docker run" in s.get("run", "")]
    assert len(checks) == 4
    # A read-only root filesystem would hide files the app user can change.
    [permissions] = [c for c in checks if "check_image_permissions.py" in c["run"]]
    assert "--read-only" not in permissions["run"]
    assert permissions["run"].split()[-2:] == ["/app", "/opt/venv"]
    assert "sqlite3 dpkg-source" in checks[-1]["run"]
    assert "locale -a" in checks[-1]["run"]
    for check in checks:
        assert check["env"]["IMAGE"] == "${{ needs.build-pr-image.outputs.image-id }}"
        assert "--pull=never" in check["run"]
        assert "--network none" in check["run"]


def test_push_image_and_scan_stay_separate_from_pr_builds() -> None:
    publisher = JOBS["publish-image"]
    assert publisher["if"] == (
        "github.event_name == 'push' || (github.event_name == 'workflow_dispatch' "
        "&& inputs.run_full_ci)"
    )
    assert publisher["permissions"]["packages"] == "write"
    build = inputs("publish-image", "docker/build-push-action")
    assert build["push"] is True
    assert build["cache-to"].startswith("type=registry,")
    assert JOBS["security-scan"]["needs"] == ["publish-image"]
    assert JOBS["security-scan"]["if"] == "github.event_name == 'push'"
