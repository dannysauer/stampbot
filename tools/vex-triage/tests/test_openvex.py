from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import statement

from vex_triage.openvex import (
    add_not_affected,
    carry_forward,
    covers,
    unversioned,
    validate,
    vulnerability_url,
)

REPOSITORY = Path(__file__).resolve().parents[3]


def test_the_repositorys_document_is_valid() -> None:
    document = json.loads((REPOSITORY / ".openvex.json").read_text(encoding="utf-8"))
    assert validate(document) == []


@pytest.mark.parametrize(
    ("purl", "expected"),
    [
        ("pkg:deb/debian/util-linux@2.41-5?arch=amd64", "pkg:deb/debian/util-linux"),
        ("pkg:deb/debian/libstdc%2B%2B6@14.2.0-19", "pkg:deb/debian/libstdc%2B%2B6"),
        ("pkg:pypi/protobuf", "pkg:pypi/protobuf"),
        ("pkg:npm/@scope/name@1.0", "pkg:npm/@scope/name"),
    ],
)
def test_unversioned(purl: str, expected: str) -> None:
    assert unversioned(purl) == expected


@pytest.mark.parametrize(
    ("products", "covered"),
    [
        ([{"@id": "pkg:deb/debian/liba"}], True),
        ([{"@id": "pkg:deb/debian/liba@1.0?arch=amd64"}], True),
        ([{"@id": "pkg:deb/debian/libab"}], False),
        ([{"@id": "pkg:oci/stampbot"}], True),
        ([{"@id": "pkg:oci/stampbot", "subcomponents": [{"@id": "pkg:deb/debian/liba"}]}], True),
        ([{"@id": "pkg:oci/stampbot", "subcomponents": [{"@id": "pkg:deb/debian/b"}]}], False),
    ],
)
def test_covers(document: dict[str, Any], products: list[Any], covered: bool) -> None:
    document["statements"] = [statement("CVE-1", products=products)]
    assert covers(document, "CVE-1", "pkg:deb/debian/liba") is covered
    assert not covers(document, "CVE-2", "pkg:deb/debian/liba")


def add(document: dict[str, Any], *purls: str) -> None:
    add_not_affected(
        document,
        vulnerability_id="CVE-1",
        title="Example flaw",
        justification="vulnerable_code_not_present",
        impact_statement="Only the client library ships.",
        purls=purls,
    )


def test_a_new_statement_is_complete(document: dict[str, Any]) -> None:
    add(document, "pkg:deb/debian/liba")
    assert document["statements"] == [
        {
            "vulnerability": {
                "@id": "https://nvd.nist.gov/vuln/detail/CVE-1",
                "name": "CVE-1",
                "description": "Example flaw",
            },
            "products": [{"@id": "pkg:deb/debian/liba"}],
            "status": "not_affected",
            "justification": "vulnerable_code_not_present",
            "impact_statement": "Only the client library ships.",
        }
    ]


def test_a_reviewed_statement_does_not_change(document: dict[str, Any]) -> None:
    reviewed = statement("CVE-1", "pkg:deb/debian/z", impact_statement="Reviewed.")
    document["statements"] = [copy.deepcopy(reviewed)]
    add(document, "pkg:deb/debian/liba")

    first, second = document["statements"]
    assert first == reviewed
    assert second["products"] == [{"@id": "pkg:deb/debian/liba"}]


def test_carry_forward_adds_only_what_the_document_lacks(document: dict[str, Any]) -> None:
    """A package that main gained since stays, and nothing is stated twice."""
    on_main = statement("CVE-1", "pkg:deb/debian/a", "pkg:deb/debian/c")
    edited = statement("CVE-1", "pkg:deb/debian/b", impact_statement="Edited by a reviewer.")
    document["statements"] = [on_main]
    proposed = {
        "statements": [
            statement("CVE-1", "pkg:deb/debian/a"),
            {**edited, "products": [{"@id": "pkg:deb/debian/a"}, *edited["products"]]},
            statement("CVE-2", "pkg:deb/debian/fixed-since"),
        ]
    }

    assert carry_forward(document, proposed, ["CVE-1"]) == ["CVE-1"]
    assert document["statements"] == [on_main, edited]


def test_carry_forward_compares_the_packages_inside_an_image(document: dict[str, Any]) -> None:
    def image(*purls: str) -> list[dict[str, Any]]:
        return [{"@id": "pkg:oci/stampbot", "subcomponents": [{"@id": purl} for purl in purls]}]

    on_main = statement("CVE-1", products=image("pkg:deb/debian/a"))
    document["statements"] = [on_main]
    same = {"statements": [on_main]}
    more = {
        "statements": [
            statement("CVE-1", products=image("pkg:deb/debian/a", "pkg:x/b")),
            statement("CVE-1", products=image("pkg:x/b")),
        ]
    }

    assert carry_forward(document, same, ["CVE-1"]) == []
    assert document["statements"] == [on_main]
    assert carry_forward(document, more, ["CVE-1"]) == ["CVE-1"]
    assert document["statements"] == [on_main, statement("CVE-1", products=image("pkg:x/b"))]
    assert validate(document) == []


def test_vulnerability_url_depends_on_the_database() -> None:
    assert vulnerability_url("CVE-1") == "https://nvd.nist.gov/vuln/detail/CVE-1"
    assert vulnerability_url("GHSA-a-b") == "https://github.com/advisories/GHSA-a-b"


def test_validate_reports_each_problem(document: dict[str, Any]) -> None:
    broken = {
        "@context": "wrong",
        "author": "",
        "timestamp": "t",
        "version": True,
        "statements": [
            "not an object",
            {"vulnerability": {}, "products": [{}], "status": "maybe"},
            statement("CVE-1", "pkg:x", justification="trust_me"),
            statement("CVE-2", "pkg:x", justification=None),
            statement("CVE-3", "pkg:x", status="affected"),
            statement("CVE-3", "pkg:x", status="affected", action_statement="Upgrade."),
            statement("CVE-4", products=[{"@id": "pkg:x"}, "pkg:y"]),
            {"vulnerability": {"name": "CVE-5"}, "status": "fixed"},
            {"vulnerability": {"name": "CVE-7"}, "status": "fixed", "products": {"@id": "x"}},
            statement("CVE-6", products=[{"@id": "pkg:oci/x", "subcomponents": [{}]}]),
        ],
    }
    problems = "\n".join(validate(broken))
    for expected in [
        "'@context'",
        "'@id' must be",
        "'author' must be",
        "'version' must be",
        "statement 0 isn't a JSON object",
        "'vulnerability.name'",
        "statement 1 (?): every product needs a non-empty '@id'",
        "(CVE-7): every product needs a non-empty '@id'",
        "statement 9 (CVE-6): every subcomponent needs a non-empty '@id'",
        "'status' must be one of",
        "unknown justification 'trust_me'",
        "(CVE-2): not_affected needs",
        "(CVE-3): affected needs an action_statement",
        "duplicate statement for pkg:x",
        "(CVE-4): every product needs a non-empty '@id'",
        "(CVE-5): every product needs a non-empty '@id'",
    ]:
        assert expected in problems


def test_validate_rejects_non_documents(document: dict[str, Any]) -> None:
    assert validate([]) == ["the document isn't a JSON object"]
    assert validate({**document, "statements": None})[-1] == "'statements' must be a list"
