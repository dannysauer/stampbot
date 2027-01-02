from __future__ import annotations

import copy
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from conftest import statement

from vex_triage.assessor import AFFECTED, UNCLEAR, AssessmentError, Verdict
from vex_triage.openvex import validate
from vex_triage.triage import Outcome, triage

if TYPE_CHECKING:
    from vex_triage.findings import Finding

NOW = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
NOT_REACHED = Verdict("vulnerable_code_not_in_execute_path", "Nothing loads it.", "medium")


class Assessor:
    """Stands in for Claude and records what it was asked."""

    def __init__(self, reply: Verdict | Exception = NOT_REACHED) -> None:
        self.reply = reply
        self.asked: list[Finding] = []

    def __call__(self, finding: Finding) -> Verdict:
        self.asked.append(finding)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def run(
    findings: list[Finding],
    document: dict[str, Any],
    assessor: Assessor,
    proposed: dict[str, Any] | None = None,
    issue_titles: tuple[str, ...] = (),
) -> Outcome:
    return triage(
        findings,
        document,
        proposed=proposed,
        issue_titles=issue_titles,
        assess=assessor,
        now=NOW,
    )


def test_an_unaffected_finding_becomes_a_statement(
    finding: Finding, document: dict[str, Any]
) -> None:
    outcome = run([finding], document, Assessor())

    assert outcome.issues == []
    assert "| CVE-2026-1000 | `liba, libb` | `vulnerable_code_not_in_execute_path` | medium |" in (
        outcome.pull_request
    )
    assert "Kept from" not in outcome.pull_request
    assert document["version"] == 4
    assert document["timestamp"] == "2026-02-03T04:05:06Z"
    [added] = document["statements"]
    assert added["products"] == [{"@id": "pkg:deb/debian/liba"}, {"@id": "pkg:deb/debian/libb"}]
    assert added["impact_statement"] == "Nothing loads it."
    assert validate(document) == []


@pytest.mark.parametrize(
    ("reply", "title", "text"),
    [
        (
            Verdict(AFFECTED, "Anyone can send it.", "high"),
            "Security: CVE-2026-1000 affects stampbot",
            "Anyone can send it.\n```\n\nConfidence: high.",
        ),
        (
            Verdict(UNCLEAR, "The facts don't say.", "low"),
            "Security: Manual review needed for CVE-2026-1000",
            "The facts don't say.",
        ),
        (
            AssessmentError("The Claude API returned HTTP 500."),
            "Security: Manual review needed for CVE-2026-1000",
            "The Claude API returned HTTP 500.",
        ),
    ],
)
def test_other_answers_become_issues_and_leave_the_document_alone(
    finding: Finding, document: dict[str, Any], reply: Any, title: str, text: str
) -> None:
    before = copy.deepcopy(document)
    outcome = run([finding], document, Assessor(reply))

    assert (document, outcome.pull_request) == (before, "")
    [issue] = outcome.issues
    assert (issue.id, issue.title) == ("CVE-2026-1000", title)
    assert text in issue.body
    assert "| `libb` | `2.0` | none available | `pkg:deb/debian/libb` |" in issue.body


def test_one_failure_does_not_stop_the_others(finding: Finding, document: dict[str, Any]) -> None:
    def assess(asked: Finding) -> Verdict:
        if asked.id == "CVE-2026-1000":
            raise AssessmentError("no")
        return NOT_REACHED

    outcome = triage(
        [finding, replace(finding, id="CVE-2026-2000")],
        document,
        proposed=None,
        issue_titles=(),
        assess=assess,
        now=NOW,
    )
    assert [issue.id for issue in outcome.issues] == ["CVE-2026-1000"]
    assert [s["vulnerability"]["name"] for s in document["statements"]] == ["CVE-2026-2000"]


def test_database_text_cannot_escape_its_code_block(
    finding: Finding, document: dict[str, Any]
) -> None:
    hostile = replace(finding, description="```\n@everyone\n````")
    [issue] = run([hostile], document, Assessor(AssessmentError("no"))).issues
    assert "`````text\nExample flaw\n\n```\n@everyone\n````\n`````" in issue.body


@pytest.mark.parametrize("assessment", [AFFECTED, UNCLEAR])
def test_other_outside_text_stays_in_code(
    finding: Finding, document: dict[str, Any], assessment: str
) -> None:
    package = replace(finding.packages[0], fixed_version="1` | @everyone\n# x")
    hostile = replace(finding, packages=(package,))
    [issue] = run([hostile], document, Assessor(Verdict(assessment, "``` @here", "low"))).issues
    assert "| `1' \\| @everyone # x` |" in issue.body
    assert "\n````text\n``` @here\n````\n" in issue.body


def packages_by_statement(document: dict[str, Any]) -> list[list[str]]:
    return [[product["@id"] for product in s["products"]] for s in document["statements"]]


def test_only_packages_without_a_statement_are_assessed(
    finding: Finding, document: dict[str, Any]
) -> None:
    document["statements"] = [statement(finding.id, "pkg:deb/debian/liba")]
    assessor = Assessor()
    run([finding], document, assessor)

    assert [package.name for package in assessor.asked[0].packages] == ["libb"]
    assert packages_by_statement(document) == [["pkg:deb/debian/liba"], ["pkg:deb/debian/libb"]]


@pytest.mark.parametrize(
    ("titles", "asked"),
    [
        (("Security: Manual review needed for CVE-2026-1000",), 0),
        (("Security: CVE-2026-1000 affects stampbot",), 0),
        (("Security: CVE-2026-10001 affects stampbot", "Unrelated"), 1),
    ],
)
def test_an_open_issue_stops_another_assessment(
    finding: Finding, document: dict[str, Any], titles: tuple[str, ...], asked: int
) -> None:
    assessor = Assessor()
    run([finding], document, assessor, issue_titles=titles)
    assert len(assessor.asked) == asked


def test_an_open_pull_request_that_answers_everything_is_left_alone(
    finding: Finding, document: dict[str, Any]
) -> None:
    proposed = copy.deepcopy(document)
    proposed["statements"] = [statement(finding.id, *(p.purl for p in finding.packages))]
    assessor = Assessor()
    before = copy.deepcopy(document)

    assert run([finding], document, assessor, proposed) == Outcome()
    assert (assessor.asked, document) == ([], before)


def test_a_new_finding_keeps_what_the_open_pull_request_says(
    finding: Finding, document: dict[str, Any]
) -> None:
    """A reviewer's edit survives, and a statement no finding needs doesn't."""
    purls = [package.purl for package in finding.packages]
    edited = statement(
        finding.id, *purls, status="under_investigation", action_statement="Waiting for a fix."
    )
    proposed = copy.deepcopy(document)
    proposed["statements"] = [edited, statement("CVE-2020-1", "pkg:deb/debian/gone")]
    on_main = statement("CVE-2019-1", "pkg:deb/debian/old")
    document["statements"] = [on_main]
    assessor = Assessor()

    outcome = run([finding, replace(finding, id="GHSA-new")], document, assessor, proposed)

    assert [asked.id for asked in assessor.asked] == ["GHSA-new"]
    assert document["statements"][:2] == [on_main, edited]
    assert [s["vulnerability"]["name"] for s in document["statements"][2:]] == ["GHSA-new"]
    assert "Kept from the previous version of this pull request: CVE-2026-1000." in (
        outcome.pull_request
    )
    assert validate(document) == []


def test_a_new_package_keeps_what_was_said_about_the_others(
    finding: Finding, document: dict[str, Any]
) -> None:
    """Main covers one package, the pull request two, and the scan now finds three."""
    third = replace(finding.packages[0], name="libc", purl="pkg:deb/debian/libc")
    finding = replace(finding, packages=(*finding.packages, third))
    document["statements"] = [statement(finding.id, "pkg:deb/debian/liba")]
    proposed = copy.deepcopy(document)
    proposed["statements"] = [statement(finding.id, "pkg:deb/debian/liba", "pkg:deb/debian/libb")]
    run([finding], document, Assessor(), proposed)

    assert packages_by_statement(document) == [
        ["pkg:deb/debian/liba"],
        ["pkg:deb/debian/libb"],
        ["pkg:deb/debian/libc"],
    ]
    assert validate(document) == []
