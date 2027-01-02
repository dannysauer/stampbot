from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from conftest import answer, api_client, message

from vex_triage.assessor import SCHEMA, AssessmentError, Verdict, assess

if TYPE_CHECKING:
    from vex_triage.findings import Finding


JSON = {"content-type": "application/json"}


def test_the_request_and_the_verdict(finding: Finding) -> None:
    requests: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json=message(answer()))

    verdict = assess(api_client(reply), finding)

    assert verdict == Verdict(
        "vulnerable_code_not_in_execute_path", "Stampbot never loads the library.", "high"
    )
    [request] = requests
    body = json.loads(request.content)
    assert request.headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert body["fallbacks"] == "default"
    assert body["output_config"] == {
        "effort": "high",
        "format": {"type": "json_schema", "schema": SCHEMA},
    }
    # Database text stays in the user turn, apart from the instructions.
    assert finding.description not in body["system"]
    sent = json.loads(body["messages"][0]["content"])
    assert sent["description"] == finding.description
    assert [package["purl"] for package in sent["packages"]] == [p.purl for p in finding.packages]


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx2.Response(401, json={"error": {"message": "nope"}}), "HTTP 401"),
        (httpx2.Response(529, json={}), "HTTP 529"),
        (httpx2.Response(200, json=message(None, "refusal")), r"\(refusal\)"),
        (httpx2.Response(200, json=message('{"expl', "max_tokens")), r"\(max_tokens\)"),
        (
            httpx2.Response(200, json=message(answer(), "schema_enforcement_failed")),
            "schema_enforcement_failed",
        ),
        (httpx2.Response(200, text="<html>", headers=JSON), "couldn't be read"),
        (httpx2.Response(200, text="<html>"), "requested format"),
        (httpx2.Response(200, json={**message(answer()), "content": None}), "requested format"),
    ],
)
def test_no_usable_answer_says_why(
    finding: Finding, response: httpx2.Response, reason: str
) -> None:
    with pytest.raises(AssessmentError, match=reason):
        assess(api_client(lambda _request: response), finding)


def test_an_unreachable_api_says_so(finding: Finding) -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route", request=request)

    with pytest.raises(AssessmentError, match="couldn't be reached"):
        assess(api_client(fail), finding)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "Sure! {}",
        "[]",
        "{}",
        answer(assessment="trust_me"),
        answer(confidence="total"),
        answer(explanation=" "),
        answer(explanation=None),
        answer(extra="field"),
    ],
)
def test_a_reply_outside_the_schema_is_refused(finding: Finding, text: Any) -> None:
    client = api_client(lambda _request: httpx2.Response(200, json=message(text)))
    with pytest.raises(AssessmentError, match="requested format"):
        assess(client, finding)
