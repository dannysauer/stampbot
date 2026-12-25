# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Remove GitHub credentials from text that leaves the process."""

import re

REDACTED = "[REDACTED]"

# GitHub's prefixed tokens. Installation tokens have been `ghs_APPID_JWT` since
# 2026, about 520 characters with dots, dashes, and underscores, so the pattern
# doesn't assume a length or a purely alphanumeric body. The minimum keeps a
# bare prefix in prose readable.
# https://github.blog/changelog/2026-10-02-stateless-github-app-installation-tokens-rolled-out/
_TOKEN_PATTERN = re.compile(r"gh[oprsu]_[A-Za-z0-9_.-]{20,}|github_pat_[A-Za-z0-9_]+")


def redact_tokens(text: str) -> str:
    """Replace every GitHub token in ``text``.

    Args:
        text: Text that may quote a GitHub request or response.

    Returns:
        The text with each token replaced by ``[REDACTED]``.
    """
    return _TOKEN_PATTERN.sub(REDACTED, text)
