# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Bookkeeping shared by every GitHub API operation."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from stampbot.metrics import github_api_request_duration_seconds, github_api_requests_total

if TYPE_CHECKING:
    from github import Github
    from github.PullRequest import PullRequest
    from opentelemetry.trace import Span


class Operation:
    """One GitHub API operation, timed and counted once whichever way it ends."""

    def __init__(
        self,
        metric: str,
        connect: Callable[[], Github],
        log_fields: dict[str, Any],
        span: Span | None,
    ) -> None:
        """Start the clock.

        Args:
            metric: ``operation`` label for the GitHub API metrics.
            connect: Returns an authenticated client.
            log_fields: Structured fields for log records about this operation.
            span: Active tracing span, or None when tracing is off.
        """
        self.log_fields = log_fields
        self.span = span
        self._metric = metric
        self._connect = connect
        self._client: Github | None = None
        self._start_time = time.time()
        self._clock_stopped = False
        self._finished = False

    @property
    def client(self) -> Github:
        """Authenticated client, created on first use.

        Creating it inside the operation makes a failed token exchange count as
        a failed operation.
        """
        if self._client is None:
            self._client = self._connect()
        return self._client

    def get_pull(self, repo_full_name: str, pr_number: int) -> PullRequest:
        """Return a lazy pull request, which costs no request until it is read."""
        return self.client.get_repo(repo_full_name).get_pull(pr_number)

    def stop_clock(self) -> None:
        """Record the duration now, before follow-up requests that shouldn't count."""
        if not self._clock_stopped:
            self._clock_stopped = True
            github_api_request_duration_seconds.labels(operation=self._metric).observe(
                time.time() - self._start_time
            )

    def finish(self, status: str) -> bool:
        """Count the operation, unless it was already counted.

        A method calls this itself to record a more specific status than the
        ``success`` or ``failure`` it would otherwise get.

        Args:
            status: ``status`` label for the request counter.

        Returns:
            True when this call counted the operation.
        """
        if self._finished:
            return False
        self._finished = True
        self.stop_clock()
        github_api_requests_total.labels(operation=self._metric, status=status).inc()
        return True
