"""Command line for the scheduled security scan."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import anthropic

from vex_triage import TriageError
from vex_triage.assessor import AssessmentError, Verdict, assess
from vex_triage.findings import Finding, read_findings
from vex_triage.openvex import check
from vex_triage.triage import Outcome, triage


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise TriageError(f"{path}: not valid JSON ({error})") from error


def _read_vex(path: Path) -> dict[str, Any]:
    document: dict[str, Any] = _read_json(path)
    check(document, str(path))
    return document


def _without_key(_finding: Finding) -> Verdict:
    raise AssessmentError("The `ANTHROPIC_API_KEY` repository secret isn't set.")


def _assess(args: argparse.Namespace) -> None:
    """Triage a scan and write the results where the workflow expects them."""
    document = _read_vex(args.vex)
    outcome = triage(
        read_findings(_read_json(args.report)),
        document,
        proposed=_read_vex(args.proposed) if args.proposed.exists() else None,
        issue_titles=[issue["title"] for issue in _read_json(args.issues)],
        # An unset Actions secret arrives as an empty string.
        assess=partial(assess, anthropic.Anthropic())
        if os.environ.get("ANTHROPIC_API_KEY")
        else _without_key,
        now=datetime.now(UTC),
    )
    args.output.mkdir(parents=True, exist_ok=True)
    if outcome.pull_request:
        check(document, "the updated document")
        text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
        (args.output / "openvex.json").write_text(text, encoding="utf-8")
        (args.output / "pull-request.md").write_text(outcome.pull_request, encoding="utf-8")
    for issue in outcome.issues:
        (args.output / f"{issue.id}.md").write_text(issue.body, encoding="utf-8")
    _report(outcome)


def _report(outcome: Outcome) -> None:
    """Print a summary and set the workflow step's outputs.

    Only IDs and fixed text go to the log, because the runner acts on lines that
    look like workflow commands.
    """
    print("VEX statements changed" if outcome.pull_request else "No VEX statements to add")
    for issue in outcome.issues:
        print(f"Issue to open: {issue.title}")
    if github_output := os.environ.get("GITHUB_OUTPUT"):
        issues = [{"id": issue.id, "title": issue.title} for issue in outcome.issues]
        with Path(github_output).open("a", encoding="utf-8") as output:
            output.write(f"changed={json.dumps(bool(outcome.pull_request))}\n")
            output.write(f"issues={json.dumps(issues)}\n")


def main(argv: Sequence[str] | None = None) -> int:
    """Run one subcommand and return the exit status."""
    parser = argparse.ArgumentParser(prog="vex-triage", description=__doc__)
    commands = parser.add_subparsers(required=True)

    scan = commands.add_parser("assess", help="assess the new findings in a Trivy report")
    scan.set_defaults(run=_assess)
    scan.add_argument("report", type=Path, help="Trivy's JSON report")
    scan.add_argument("vex", type=Path, help="the OpenVEX document on the main branch")
    scan.add_argument(
        "--proposed",
        type=Path,
        required=True,
        help="the OpenVEX document in the open pull request; the file may be missing",
    )
    scan.add_argument(
        "--issues", type=Path, required=True, help="JSON list of open security issues with titles"
    )
    scan.add_argument(
        "--output",
        type=Path,
        required=True,
        help="directory for the updated document and the pull request and issue text",
    )

    validate = commands.add_parser("validate", help="check an OpenVEX document")
    validate.set_defaults(run=lambda args: _read_vex(args.vex))
    validate.add_argument("vex", type=Path)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (TriageError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
