from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest
from conftest import answer, api_client, message, statement

from vex_triage import cli


def trivy(*vulnerability_ids: str) -> dict[str, Any]:
    return {
        "Results": [
            {
                "Class": "os-pkgs",
                "Vulnerabilities": [
                    {
                        "VulnerabilityID": vulnerability_id,
                        "PkgName": "liba",
                        "InstalledVersion": "1.0",
                        "Severity": "CRITICAL",
                        "PkgIdentifier": {"PURL": "pkg:deb/debian/liba@1.0"},
                    }
                    for vulnerability_id in vulnerability_ids
                ],
            }
        ]
    }


class Workspace:
    """The files one workflow run works on."""

    def __init__(self, root: Path, document: dict[str, Any]) -> None:
        self.root = root
        self.write("vex.json", document)
        self.write("report.json", trivy("CVE-1"))
        self.write("issues.json", [])

    def write(self, name: str, content: Any) -> None:
        (self.root / name).write_text(json.dumps(content), encoding="utf-8")

    def assess(self) -> int:
        paths = [str(self.root / name) for name in ("report.json", "vex.json")]
        options = [
            f"--proposed={self.root / 'proposed.json'}",
            f"--issues={self.root / 'issues.json'}",
            f"--output={self.root / 'out'}",
        ]
        return cli.main(["assess", *paths, *options])

    @property
    def vex(self) -> Any:
        return json.loads((self.root / "vex.json").read_text(encoding="utf-8"))

    @property
    def outputs(self) -> dict[str, Any]:
        lines = (self.root / "github-output").read_text(encoding="utf-8").splitlines()
        return {key: json.loads(value) for key, _, value in (li.partition("=") for li in lines)}


@pytest.fixture
def workspace(
    tmp_path: Path, document: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> Workspace:
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github-output"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unused")
    client = api_client(lambda _request: httpx2.Response(200, json=message(answer())))
    monkeypatch.setattr(anthropic, "Anthropic", lambda: client)
    return Workspace(tmp_path, document)


def test_assess_writes_the_document_and_the_pull_request(workspace: Workspace) -> None:
    before = workspace.vex
    assert workspace.assess() == 0
    assert workspace.outputs == {"changed": True, "issues": []}
    assert workspace.vex == before
    updated = workspace.root / "out" / "openvex.json"
    assert {path.name for path in updated.parent.iterdir()} == {"openvex.json", "pull-request.md"}
    assert json.loads(updated.read_text(encoding="utf-8"))["version"] == before["version"] + 1
    assert cli.main(["validate", str(updated)]) == 0


@pytest.mark.parametrize("key", [None, ""])
def test_a_missing_key_files_issues_for_a_person(
    workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    key: str | None,
) -> None:
    if key is None:
        monkeypatch.delenv("ANTHROPIC_API_KEY")
    else:
        monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    before = workspace.vex

    assert workspace.assess() == 0
    title = "Security: Manual review needed for CVE-1"
    assert workspace.outputs == {"changed": False, "issues": [{"id": "CVE-1", "title": title}]}
    assert workspace.vex == before
    assert "`ANTHROPIC_API_KEY` repository secret isn't set" in (
        workspace.root / "out" / "CVE-1.md"
    ).read_text(encoding="utf-8")
    assert title in capsys.readouterr().out


def test_assess_reads_the_open_pull_request_and_issues(workspace: Workspace) -> None:
    workspace.write("report.json", trivy("CVE-1", "CVE-2"))
    workspace.write("issues.json", [{"number": 7, "title": "Security: CVE-2 affects stampbot"}])
    proposed = statement("CVE-1", "pkg:deb/debian/liba")
    workspace.write("proposed.json", {**workspace.vex, "statements": [proposed]})

    assert workspace.assess() == 0
    assert workspace.outputs == {"changed": False, "issues": []}


def test_assess_runs_outside_a_workflow(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT")
    assert workspace.assess() == 0


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("report.json", "{", "report.json: not valid JSON"),
        ("report.json", "[]", "isn't in Trivy's format"),
        ("vex.json", "[]", "vex.json: the document isn't a JSON object"),
        ("proposed.json", "{}", "proposed.json: '@context' must be"),
    ],
)
def test_unusable_input_fails_the_run(
    workspace: Workspace,
    capsys: pytest.CaptureFixture[str],
    name: str,
    content: str,
    expected: str,
) -> None:
    (workspace.root / name).write_text(content, encoding="utf-8")
    assert workspace.assess() == 1
    assert expected in capsys.readouterr().err
    assert not (workspace.root / "github-output").exists()


def test_a_missing_file_fails_the_run(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["validate", "/nonexistent/vex.json"]) == 1
    assert "nonexistent" in capsys.readouterr().err
