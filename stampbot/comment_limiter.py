# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Limit the comments that people without repository access can cause."""

from __future__ import annotations

import time
from collections import deque
from typing import TYPE_CHECKING, Literal

from cachetools import LRUCache, TTLCache

from stampbot.logger import get_logger
from stampbot.metrics import comments_suppressed_total

if TYPE_CHECKING:
    from stampbot.review_requests import EventContext

logger = get_logger(__name__)

WINDOW_SECONDS = 3600
# Comments of one kind that a replica posts per installation in any window. GitHub
# refuses an App's requests after about 500 pieces of new content in an hour, and
# approvals count toward that too.
COMMENTS_PER_WINDOW = 60
# Bounds on the comments and budgets one replica remembers.
RECENT_COMMENTS_SIZE = 4096
BUDGETS_SIZE = 1024

CommentKind = Literal["help", "config_error", "team_rule"]


class CommentLimiter:
    """Decide whether to post a comment that anyone might have triggered.

    Asking for help or opening a pull request needs no repository permission,
    so without a limit one person could make Stampbot post until GitHub blocks
    the installation. The same text goes on a pull request once per window, and
    each installation has a budget per window for each kind of comment. The kinds
    don't share one, so asking for help can't stop a notice about a broken policy.

    Approvals and dismissals never go through here. They already need a person
    with access, and a dropped dismissal would leave a revoked approval active.

    The state is per replica and lives in memory, so N replicas allow up to N
    times the limits. It's only used from the event loop and needs no lock.
    """

    def __init__(self) -> None:
        """Create a limiter that hasn't seen any comments."""
        self._recent: TTLCache[tuple[int, str, int, str], bool] = TTLCache(
            maxsize=RECENT_COMMENTS_SIZE, ttl=WINDOW_SECONDS
        )
        self._posted_at: LRUCache[tuple[int, CommentKind], deque[float]] = LRUCache(
            maxsize=BUDGETS_SIZE
        )

    def claim(self, kind: CommentKind, context: EventContext, body: str) -> bool:
        """Claim a comment, or count and log why it won't be posted.

        Args:
            kind: What the comment is.
            context: Pull request the comment is for.
            body: Comment text.

        Returns:
            True when the caller should post the comment.
        """
        key = (*context.target, body)
        if key in self._recent:
            return self._suppress(kind, context, "repeat")

        posted_at = self._posted_at.setdefault(
            (context.installation_id, kind), deque(maxlen=COMMENTS_PER_WINDOW)
        )
        now = time.monotonic()
        if len(posted_at) == COMMENTS_PER_WINDOW and now - posted_at[0] < WINDOW_SECONDS:
            return self._suppress(kind, context, "budget")

        posted_at.append(now)
        self._recent[key] = True
        return True

    def forget(self, context: EventContext, body: str) -> None:
        """Let a claimed comment be tried again because posting it failed.

        The attempt stays in the installation's budget. Otherwise a locked
        conversation would let someone cause failing requests without limit.
        """
        self._recent.pop((*context.target, body), None)

    @staticmethod
    def _suppress(
        kind: CommentKind, context: EventContext, reason: Literal["repeat", "budget"]
    ) -> bool:
        """Record a comment that won't be posted."""
        comments_suppressed_total.labels(comment=kind, reason=reason).inc()
        logger.info(
            "Not posting a %s comment on PR #%d in %s (%s)",
            kind,
            context.pr_number,
            context.repo_full_name,
            reason,
            extra={**context.log_fields, "comment": kind, "reason": reason},
        )
        return False
