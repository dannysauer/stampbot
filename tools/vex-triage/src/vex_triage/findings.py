"""Read the findings that need an answer from a Trivy JSON report."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from vex_triage import TriageError
from vex_triage.openvex import covers, unversioned

SEVERITIES = {"HIGH", "CRITICAL"}
# Finding IDs become file names and issue titles.
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")


@dataclass(frozen=True)
class Package:
    """One installed package a vulnerability was reported in."""

    name: str
    installed_version: str
    fixed_version: str
    purl: str


@dataclass(frozen=True)
class Finding:
    """One vulnerability and every package it was reported in."""

    id: str
    severity: str
    title: str
    description: str
    url: str
    packages: tuple[Package, ...]

    @property
    def package_names(self) -> str:
        """The distinct package names, for a heading or table cell."""
        return ", ".join(dict.fromkeys(package.name for package in self.packages))


def read_findings(report: Any) -> list[Finding]:
    """Return the high and critical findings in a report, sorted by ID.

    Args:
        report: Trivy's parsed JSON output.

    Raises:
        TriageError: If the report isn't in the format Trivy writes, so a broken
            scan can't pass for a clean one.
    """
    findings: dict[str, Finding] = {}
    try:
        for result in report["Results"] or []:
            for entry in result.get("Vulnerabilities") or []:
                if entry["Severity"] not in SEVERITIES:
                    continue
                finding = _finding(entry, result.get("Class"))
                known = findings.get(finding.id)
                if known:
                    finding = replace(known, packages=known.packages + finding.packages)
                findings[finding.id] = finding
    except (KeyError, TypeError, AttributeError) as error:
        raise TriageError(f"the scan report isn't in Trivy's format ({error!r})") from error
    return [_with_unique_packages(findings[key]) for key in sorted(findings)]


def _finding(entry: Mapping[str, Any], package_class: str | None) -> Finding:
    if not _ID.fullmatch(entry["VulnerabilityID"]):
        raise TriageError(f"unexpected vulnerability ID {entry['VulnerabilityID']!r}")
    name = entry["PkgName"]
    # The image holds only Debian and Python packages.
    guess = f"pkg:{'pypi' if package_class == 'lang-pkgs' else 'deb/debian'}/{name}"
    purl = unversioned(entry.get("PkgIdentifier", {}).get("PURL") or guess)
    return Finding(
        id=entry["VulnerabilityID"],
        severity=entry["Severity"],
        title=entry.get("Title") or "",
        description=entry.get("Description") or "",
        url=entry.get("PrimaryURL") or "",
        packages=(Package(name, entry["InstalledVersion"], entry.get("FixedVersion") or "", purl),),
    )


def _with_unique_packages(finding: Finding) -> Finding:
    by_purl: dict[str, Package] = {}
    for package in finding.packages:
        by_purl.setdefault(package.purl, package)
    return replace(finding, packages=tuple(by_purl[purl] for purl in sorted(by_purl)))


def uncovered(findings: Iterable[Finding], document: Mapping[str, Any]) -> list[Finding]:
    """Return the findings, and their packages, that a document doesn't mention."""
    remaining = []
    for finding in findings:
        packages = tuple(p for p in finding.packages if not covers(document, finding.id, p.purl))
        if packages:
            remaining.append(replace(finding, packages=packages))
    return remaining
