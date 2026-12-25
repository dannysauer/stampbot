# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Remove GitHub credentials from text that leaves the process."""

import re

REDACTED = "[REDACTED]"

# Installation tokens, classic personal access tokens, and fine-grained tokens.
_TOKEN_PATTERN = re.compile(r"(ghs_[A-Za-z0-9]{36}|ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]+)")


def redact_tokens(text: str) -> str:
    """Replace every GitHub token in ``text``.

    Args:
        text: Text that may quote a GitHub request or response.

    Returns:
        The text with each token replaced by ``[REDACTED]``.
    """
    return _TOKEN_PATTERN.sub(REDACTED, text)
