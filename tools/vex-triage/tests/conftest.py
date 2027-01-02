"""Shared fixtures."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest

from vex_triage.findings import Finding, Package


@pytest.fixture
def document() -> dict[str, Any]:
    """A valid OpenVEX document with no statements."""
    return {
        "@context": "https://openvex.dev/ns/v0.2.0",
        "@id": "https://example.com/vex.json",
        "author": "Example",
        "timestamp": "2026-01-01T00:00:00Z",
        "version": 3,
        "statements": [],
    }


@pytest.fixture
def finding() -> Finding:
    """A finding in two packages."""
    return Finding(
        id="CVE-2026-1000",
        severity="HIGH",
        title="Example flaw",
        description="Details from a database. cc @someone",
        url="https://avd.example.com/CVE-2026-1000",
        packages=(
            Package("liba", "1.0", "1.1", "pkg:deb/debian/liba"),
            Package("libb", "2.0", "", "pkg:deb/debian/libb"),
        ),
    )


def statement(vulnerability_id: str, *purls: str, **fields: Any) -> dict[str, Any]:
    """Build a not_affected statement."""
    return {
        "vulnerability": {"name": vulnerability_id},
        "products": [{"@id": purl} for purl in purls],
        "status": "not_affected",
        "justification": "component_not_present",
        **fields,
    }


def answer(**fields: Any) -> str:
    """Build the JSON Claude replies with."""
    return json.dumps(
        {
            "explanation": "Stampbot never loads the library.",
            "assessment": "vulnerable_code_not_in_execute_path",
            "confidence": "high",
            **fields,
        }
    )


def message(text: str | None, stop_reason: str = "end_turn") -> dict[str, Any]:
    """Build a Messages API response."""
    thinking = {"type": "thinking", "thinking": "", "signature": "s"}
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-6",
        "content": [thinking] + ([{"type": "text", "text": text}] if text is not None else []),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


type Handler = Callable[[httpx2.Request], httpx2.Response]


def api_client(handler: Handler) -> anthropic.Anthropic:
    """Build a real SDK client whose requests go to ``handler``."""
    return anthropic.Anthropic(
        api_key="unused",  # pragma: allowlist secret
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
    )
