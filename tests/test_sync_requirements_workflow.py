"""Keep dependency generation separate from publishing its outputs."""

import re
from pathlib import Path

import yaml

WORKFLOW = (Path(__file__).parents[1] / ".github/workflows/sync-requirements.yml").read_text(
    encoding="utf-8"
)
SPEC = yaml.safe_load(WORKFLOW)
GENERATE = SPEC["jobs"]["generate"]
PUBLISH = SPEC["jobs"]["publish"]


def test_generation_has_no_app_credentials_or_write_permissions() -> None:
    assert SPEC["permissions"] == {"contents": "read"}
    assert "permissions" not in GENERATE
    assert "secrets." not in WORKFLOW.split("\n  publish:", 1)[0]
    for job in (GENERATE, PUBLISH):
        checkout = job["steps"][0]
        assert checkout["uses"].startswith("actions/checkout@")
        assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w/-]+@[a-f0-9]{40}", step["uses"])


def test_publisher_accepts_only_generated_files_before_minting_a_token() -> None:
    assert PUBLISH["needs"] == "generate"
    upload = GENERATE["steps"][-1]
    _, download, commit, token, push = PUBLISH["steps"]
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["path"].splitlines() == ["poetry.lock", "requirements.txt"]
    assert download["uses"].startswith("actions/download-artifact@")
    assert download["with"] == {
        "name": upload["with"]["name"],
        "path": "${{ runner.temp }}/generated",
    }
    assert "for name in poetry.lock requirements.txt" in commit["run"]
    assert '[[ -f "$file" && ! -L "$file" && -s "$file" ]]' in commit["run"]
    assert "git hash-object -w --no-filters" in commit["run"]
    assert "git diff --cached --quiet" in commit["run"]
    assert token["uses"].startswith("actions/create-github-app-token@")
    assert token["with"]["repositories"] == "${{ github.event.repository.name }}"
    assert {k: v for k, v in token["with"].items() if k.startswith("permission-")} == {
        "permission-contents": "write"
    }
    assert token["if"] == push["if"] == "steps.commit.outputs.changed == 'true'"
    assert push["env"] == {"GH_TOKEN": "${{ steps.app-token.outputs.token }}"}
    assert 'ls-remote --refs origin "$GITHUB_REF"' in push["run"]
    assert 'push origin "HEAD:$GITHUB_REF"' in push["run"]
    assert "--force" not in push["run"]
