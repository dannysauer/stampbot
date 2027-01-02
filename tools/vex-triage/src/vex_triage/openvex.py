"""Read, extend, and check Stampbot's OpenVEX document.

Every function here except ``validate`` and ``check`` expects a document that
already passed ``check``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from vex_triage import TriageError

CONTEXT = "https://openvex.dev/ns/v0.2.0"
STATUSES = {"not_affected", "affected", "fixed", "under_investigation"}
JUSTIFICATIONS = (
    "component_not_present",
    "vulnerable_code_not_present",
    "vulnerable_code_not_in_execute_path",
    "vulnerable_code_cannot_be_controlled_by_adversary",
    "inline_mitigations_already_exist",
)


def unversioned(purl: str) -> str:
    """Return a package URL without its version and qualifiers."""
    return re.sub(r"@[^/@]*$", "", purl.split("?")[0])


def vulnerability_url(vulnerability_id: str) -> str:
    """Return the advisory page to use as a vulnerability's ``@id``."""
    if vulnerability_id.upper().startswith("GHSA-"):
        return f"https://github.com/advisories/{vulnerability_id}"
    return f"https://nvd.nist.gov/vuln/detail/{vulnerability_id}"


def _name(statement: Mapping[str, Any]) -> Any:
    return statement["vulnerability"]["name"]


def covers(document: Mapping[str, Any], vulnerability_id: str, purl: str) -> bool:
    """Return whether a statement of any status names the package.

    A product with subcomponents covers only those. A ``pkg:oci/`` product
    without any covers every package in the image.
    """
    for statement in document["statements"]:
        if _name(statement) != vulnerability_id:
            continue
        for product in statement["products"]:
            subcomponents = product.get("subcomponents")
            if not subcomponents and product["@id"].startswith("pkg:oci/"):
                return True
            if purl in {unversioned(part["@id"]) for part in subcomponents or [product]}:
                return True
    return False


def _missing(
    document: Mapping[str, Any], vulnerability_id: str, product: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    """Return the part of a product that no statement in the document covers."""

    def new(component: Mapping[str, Any]) -> bool:
        return not covers(document, vulnerability_id, unversioned(component["@id"]))

    if not product.get("subcomponents"):
        return product if new(product) else None
    subcomponents = [part for part in product["subcomponents"] if new(part)]
    return {**product, "subcomponents": subcomponents} if subcomponents else None


def carry_forward(
    document: dict[str, Any], proposed: Mapping[str, Any], vulnerability_ids: Iterable[str]
) -> list[str]:
    """Add what another document says that this one doesn't.

    The scan rebuilds its pull request from ``main``. This keeps the statements
    that pull request already proposes, including a reviewer's edits to them.

    Args:
        document: The document to extend. Its own statements don't change.
        proposed: The document in the open pull request.
        vulnerability_ids: The vulnerabilities to take.

    Returns:
        The vulnerabilities that gained a statement.
    """
    wanted = set(vulnerability_ids)
    carried = set()
    for statement in proposed["statements"]:
        name = _name(statement)
        products = [
            missing
            for product in statement["products"]
            if (missing := _missing(document, name, product))
        ]
        if name in wanted and products:
            document["statements"].append({**statement, "products": products})
            carried.add(name)
    return sorted(carried)


def add_not_affected(
    document: dict[str, Any],
    *,
    vulnerability_id: str,
    title: str,
    justification: str,
    impact_statement: str,
    purls: Iterable[str],
) -> None:
    """Add a statement that a vulnerability doesn't affect some packages.

    An existing statement for the same vulnerability stays as it is, because a
    person may have reviewed its reasoning for other packages.
    """
    document["statements"].append(
        {
            "vulnerability": {
                "@id": vulnerability_url(vulnerability_id),
                "name": vulnerability_id,
                "description": title,
            },
            "products": [{"@id": purl} for purl in purls],
            "status": "not_affected",
            "justification": justification,
            "impact_statement": impact_statement,
        }
    )


def _ids(components: Any) -> list[str | None]:
    """Return each component's ``@id``, with None for anything unusable."""
    if not isinstance(components, list):
        return [None]
    ids = [part.get("@id") if isinstance(part, Mapping) else None for part in components]
    return [part_id if isinstance(part_id, str) and part_id else None for part_id in ids]


def validate(document: Any) -> list[str]:
    """Return problems that make ``document`` unusable as Stampbot's VEX.

    This is stricter than OpenVEX 0.2.0 in two ways that match how Stampbot
    writes VEX: every statement needs ``products``, and every product needs an
    ``@id`` package URL rather than only ``identifiers`` or hashes.

    Args:
        document: The parsed OpenVEX document.

    Returns:
        One message per problem; empty when the document is valid.
    """
    if not isinstance(document, Mapping):
        return ["the document isn't a JSON object"]
    problems: list[str] = []
    if document.get("@context") != CONTEXT:
        problems.append(f"'@context' must be {CONTEXT!r}")
    for field in ("@id", "author", "timestamp"):
        if not isinstance(document.get(field), str) or not document.get(field):
            problems.append(f"'{field}' must be a non-empty string")
    version = document.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        problems.append("'version' must be a positive integer")
    statements = document.get("statements")
    if not isinstance(statements, list):
        return [*problems, "'statements' must be a list"]

    seen: set[tuple[str, ...]] = set()
    for index, statement in enumerate(statements):
        where = f"statement {index}"
        if not isinstance(statement, Mapping):
            problems.append(f"{where} isn't a JSON object")
            continue
        vulnerability = statement.get("vulnerability")
        name = vulnerability.get("name") if isinstance(vulnerability, Mapping) else None
        if not isinstance(name, str) or not name:
            problems.append(f"{where}: 'vulnerability.name' must be a non-empty string")
            name = "?"
        where = f"statement {index} ({name})"
        products = statement.get("products") or []
        product_ids = _ids(products)
        if not product_ids or None in product_ids:
            problems.append(f"{where}: every product needs a non-empty '@id'")
            products = []
        elif any(None in _ids(product.get("subcomponents", [])) for product in products):
            problems.append(f"{where}: every subcomponent needs a non-empty '@id'")
        status = statement.get("status")
        if status not in STATUSES:
            problems.append(f"{where}: 'status' must be one of {sorted(STATUSES)}")
        justification = statement.get("justification")
        if justification is not None and justification not in JUSTIFICATIONS:
            problems.append(f"{where}: unknown justification {justification!r}")
        if status == "not_affected" and not (justification or statement.get("impact_statement")):
            problems.append(f"{where}: not_affected needs a justification or impact_statement")
        if status == "affected" and not statement.get("action_statement"):
            problems.append(f"{where}: affected needs an action_statement")
        for product in products:
            for part in _ids(product.get("subcomponents") or [product]):
                key = (name, str(status), product["@id"], str(part))
                if key in seen:
                    problems.append(f"{where}: duplicate statement for {part}")
                seen.add(key)
    return problems


def check(document: Any, source: str) -> None:
    """Raise if ``document`` has any problem ``validate`` can find.

    Raises:
        TriageError: With every problem, each after ``source``.
    """
    if problems := validate(document):
        raise TriageError("\n".join(f"{source}: {problem}" for problem in problems))
