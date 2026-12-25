# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Read repository files, telling a confirmed absence from every other failure."""

from __future__ import annotations

from typing import TYPE_CHECKING

from github.GithubException import GithubException

from stampbot.logger import get_logger

if TYPE_CHECKING:
    from github.ContentFile import ContentFile
    from github.Repository import Repository

    from stampbot.github_operation import Operation

logger = get_logger(__name__)


def _get_repo_contents(
    repo: Repository,
    path: str,
    ref: str | None,
) -> list[ContentFile] | ContentFile:
    """Call PyGithub without passing ``None`` as an explicit Git ref."""
    if ref is None:
        return repo.get_contents(path)
    return repo.get_contents(path, ref=ref)


def _absence_is_confirmed(repo: Repository, ref: str | None, *, optional_repo: bool) -> bool:
    """Return whether a contents 404 proves that there is no such file.

    An optional fallback repository may itself be missing, and that is an
    answer too: one repository request that succeeds or gives a 404 settles it.
    A required repository may have the wrong ref or withhold its contents, so
    only a readable root counts. The caller fails closed on anything else.
    """
    try:
        if optional_repo:
            repo.complete()
            return True
        return isinstance(_get_repo_contents(repo, "", ref), list)
    except GithubException as e:
        return optional_repo and e.status == 404
    except Exception:
        return False


def read_repo_file(
    operation: Operation,
    repo_full_name: str,
    file_path: str,
    ref: str | None,
    *,
    optional_repo: bool,
) -> str | None:
    """Read a file, separating a confirmed absence from every other failure.

    Args:
        operation: The running ``get_file`` operation.
        repo_full_name: Repository full name (owner/repo)
        file_path: Path to file in repository
        ref: Git reference, or None for the default branch
        optional_repo: Whether the repository itself may be missing

    Returns:
        Decoded file content, or None when the file or the optional
        repository is confirmed absent.

    Raises:
        github.GithubException: If GitHub fails the read, or answers 404
            without a confirmed cause.
    """
    # Lazy: this builds the repository URL without a request, so only a
    # failed token exchange can raise here.
    repo = operation.client.get_repo(repo_full_name)
    try:
        content = _get_repo_contents(repo, file_path, ref)
    except GithubException as e:
        # The checks below cost requests of their own, which the duration
        # of the file read shouldn't include.
        operation.stop_clock()
        if e.status != 404:
            raise
        if not _absence_is_confirmed(repo, ref, optional_repo=optional_repo):
            raise
        logger.debug(
            "%s was not found in %s", file_path, repo_full_name, extra=operation.log_fields
        )
        return None
    # A list means the path is a directory, so there is no such file.
    return None if isinstance(content, list) else content.decoded_content.decode("utf-8")
