from __future__ import annotations

from typing import Any

import pytest
from conftest import statement

from vex_triage import TriageError
from vex_triage.findings import read_findings, uncovered


def entry(vulnerability_id: str, package: str, **fields: Any) -> dict[str, Any]:
    return {
        "VulnerabilityID": vulnerability_id,
        "PkgName": package,
        "InstalledVersion": "1.0",
        "Severity": "HIGH",
        "PkgIdentifier": {"PURL": f"pkg:deb/debian/{package}@1.0?arch=amd64&distro=debian-13"},
        **fields,
    }


def report(*entries: dict[str, Any], **result: Any) -> dict[str, Any]:
    return {"Results": [{"Class": "os-pkgs", "Vulnerabilities": list(entries), **result}]}


def test_groups_packages_by_vulnerability_and_sorts() -> None:
    findings = read_findings(
        report(
            entry("CVE-2", "libz", Title="t", Description="d", PrimaryURL="u", FixedVersion="2"),
            entry("CVE-1", "liba"),
            entry("CVE-2", "libb"),
            entry("CVE-2", "libz"),
        )
    )
    assert [finding.id for finding in findings] == ["CVE-1", "CVE-2"]
    assert [p.purl for p in findings[1].packages] == ["pkg:deb/debian/libb", "pkg:deb/debian/libz"]
    assert findings[1].package_names == "libb, libz"
    assert (findings[1].title, findings[1].description, findings[1].url) == ("t", "d", "u")
    assert findings[1].packages[1].fixed_version == "2"
    assert findings[0].packages[0].fixed_version == ""


def test_the_same_vulnerability_in_two_results_is_one_finding() -> None:
    first, second = report(entry("CVE-1", "liba")), report(entry("CVE-1", "libb"))
    [finding] = read_findings({"Results": first["Results"] + second["Results"]})
    assert finding.package_names == "liba, libb"


@pytest.mark.parametrize("severity", ["MEDIUM", "LOW", "UNKNOWN"])
def test_lower_severities_are_left_out(severity: str) -> None:
    assert read_findings(report(entry("CVE-1", "liba", Severity=severity))) == []


@pytest.mark.parametrize("clean", [{"Results": None}, {"Results": []}, {"Results": [{}]}, report()])
def test_a_clean_report_has_no_findings(clean: dict[str, Any]) -> None:
    assert read_findings(clean) == []


@pytest.mark.parametrize(
    ("package_class", "purl"),
    [("os-pkgs", "pkg:deb/debian/thing"), ("lang-pkgs", "pkg:pypi/thing")],
)
def test_a_missing_package_url_is_built_from_the_name(package_class: str, purl: str) -> None:
    [finding] = read_findings(
        report(entry("CVE-1", "thing", PkgIdentifier={}), Class=package_class)
    )
    assert finding.packages[0].purl == purl


@pytest.mark.parametrize(
    "broken",
    [
        None,
        [],
        {},
        {"Results": "none"},
        {"Results": [{"Vulnerabilities": [{}]}]},
        report(entry("../../etc/passwd", "liba")),
        report(entry("CVE-1\nchanged=true", "liba")),
    ],
)
def test_a_broken_report_is_refused(broken: Any) -> None:
    with pytest.raises(TriageError):
        read_findings(broken)


def test_uncovered_drops_packages_that_have_a_statement(document: dict[str, Any]) -> None:
    findings = read_findings(
        report(entry("CVE-1", "liba"), entry("CVE-1", "libb"), entry("CVE-2", "liba"))
    )
    document["statements"] = [
        statement("CVE-1", "pkg:deb/debian/liba"),
        statement("CVE-2", "pkg:deb/debian/liba", status="under_investigation"),
    ]
    [remaining] = uncovered(findings, document)
    assert (remaining.id, remaining.package_names) == ("CVE-1", "libb")
