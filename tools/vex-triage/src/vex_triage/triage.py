"""Turn new findings into VEX statements and issues."""

from __future__ import annotations

import re
import textwrap
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from vex_triage.assessor import AFFECTED, UNCLEAR, AssessmentError, Verdict
from vex_triage.findings import Finding, uncovered
from vex_triage.openvex import add_not_affected, carry_forward


@dataclass(frozen=True)
class Issue:
    """An issue to open about one finding."""

    id: str
    title: str
    body: str


@dataclass
class Outcome:
    """What one scan produced.

    ``pull_request`` is the body for the VEX pull request, or empty when the
    document didn't change.
    """

    pull_request: str = ""
    issues: list[Issue] = field(default_factory=list)


def triage(
    findings: Iterable[Finding],
    document: dict[str, Any],
    *,
    proposed: Mapping[str, Any] | None,
    issue_titles: Sequence[str],
    assess: Callable[[Finding], Verdict],
    now: datetime,
) -> Outcome:
    """Assess every finding nobody has answered yet.

    A finding is answered when ``document`` or ``proposed`` has a statement for
    it, or an open issue names it. When every answer goes to an issue, the
    document stays as it was, and so does an open pull request.

    Args:
        findings: The scan's high and critical findings.
        document: The OpenVEX document on ``main``, changed in place.
        proposed: The document in the open pull request, if there is one.
        issue_titles: Titles of the open security issues.
        assess: Returns a verdict, or raises ``AssessmentError``.
        now: The time to record on a changed document.
    """
    outcome = Outcome()
    unanswered = uncovered(findings, document)
    new = uncovered(unanswered, proposed) if proposed else unanswered
    not_affected: list[tuple[Finding, Verdict]] = []
    for finding in new:
        if _is_tracked(finding.id, issue_titles):
            continue
        try:
            verdict = assess(finding)
        except AssessmentError as error:
            outcome.issues.append(_review_issue(finding, str(error)))
            continue
        if verdict.assessment == AFFECTED:
            outcome.issues.append(_affected_issue(finding, verdict))
        elif verdict.assessment == UNCLEAR:
            outcome.issues.append(_review_issue(finding, verdict.explanation))
        else:
            not_affected.append((finding, verdict))
    if not not_affected:
        return outcome

    carried = carry_forward(document, proposed, {f.id for f in unanswered}) if proposed else []
    for finding, verdict in not_affected:
        add_not_affected(
            document,
            vulnerability_id=finding.id,
            title=finding.title,
            justification=verdict.assessment,
            impact_statement=verdict.explanation,
            purls=[package.purl for package in finding.packages],
        )
    document["version"] += 1
    document["timestamp"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    outcome.pull_request = _pull_request(not_affected, carried)
    return outcome


def _is_tracked(vulnerability_id: str, issue_titles: Sequence[str]) -> bool:
    """Return whether an issue title names the ID, and not just a longer one."""
    pattern = re.compile(rf"(?<![\w-]){re.escape(vulnerability_id)}(?![\w-])")
    return any(pattern.search(title) for title in issue_titles)


def _pull_request(statements: Sequence[tuple[Finding, Verdict]], carried: Sequence[str]) -> str:
    rows = "\n".join(
        f"| {finding.id} | {_code(finding.package_names)} "
        f"| `{verdict.assessment}` | {verdict.confidence} |"
        for finding, verdict in statements
    )
    body = f"""\
The scheduled image scan found vulnerabilities that Claude judged don't affect
Stampbot. Claude read each finding and a fixed description of the app, not the
code, so check every statement against `docs/vex.md` before merging.

| Vulnerability | Packages | Justification | Claude's confidence |
| --- | --- | --- | --- |
{rows}
"""
    if carried:
        body += f"\nKept from the previous version of this pull request: {', '.join(carried)}.\n"
    return body


def _affected_issue(finding: Finding, verdict: Verdict) -> Issue:
    return Issue(
        id=finding.id,
        title=f"Security: {finding.id} affects stampbot",
        body=f"""\
{_details(finding)}

## Claude's assessment

{_fenced(textwrap.fill(verdict.explanation, 88))}

Confidence: {verdict.confidence}. Claude read the finding and a fixed description
of the app, not the code, so confirm this before acting on it.

## Next steps

1. Update the affected packages if a fixed version is available.
2. If there's no fix, mitigate the vulnerability or record the decision to accept it.
""",
    )


def _review_issue(finding: Finding, reason: str) -> Issue:
    return Issue(
        id=finding.id,
        title=f"Security: Manual review needed for {finding.id}",
        body=f"""\
{_details(finding)}

## Why this needs a person

{_fenced(textwrap.fill(reason, 88))}

## Next steps

Decide whether the vulnerability affects Stampbot. If it doesn't, add a statement
to `.openvex.json` as `docs/vex.md` describes. If it does, update the package or
mitigate the vulnerability. The scan doesn't assess this finding again while this
issue is open.
""",
    )


def _details(finding: Finding) -> str:
    packages = "\n".join(
        f"| {_code(package.name)} | {_code(package.installed_version)} "
        f"| {_code(package.fixed_version) if package.fixed_version else 'none available'} "
        f"| {_code(package.purl)} |"
        for package in finding.packages
    )
    return f"""\
The scheduled image scan reported {finding.id} ({finding.severity.lower()}).
{finding.url}

| Package | Installed | Fixed in | Package URL |
| --- | --- | --- | --- |
{packages}

{_fenced(f"{finding.title}\n\n{finding.description}".strip())}"""


def _code(text: str) -> str:
    """Return outside text as inline code that stays in its table cell."""
    return "`" + " ".join(text.split()).replace("`", "'").replace("|", "\\|") + "`"


def _fenced(text: str) -> str:
    """Return outside text as a code block, so it can't mention or format anything."""
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"
