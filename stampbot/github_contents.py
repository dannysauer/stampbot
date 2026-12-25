# Copyright 2026 Danny Sauer
# SPDX-License-Identifier: Apache-2.0

"""Read repository files, telling a confirmed absence from every other failure."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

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


def _can_read_repo_root(repo: Repository, ref: str | None) -> bool:
    """Confirm that a file 404 did not conceal a repository, auth, or ref failure."""
    try:
        root = _get_repo_contents(repo, "", ref)
    except Exception:
        return False
    return isinstance(root, list)


def _repository_is_missing(repo: Repository) -> bool:
    """Confirm that GitHub returns 404 for the repository itself.

    Lazy repository objects never request ``GET /repos/{owner}/{repo}`` on their
    own, so a contents 404 cannot distinguish a missing file from a missing or
    inaccessible repository. This check settles that question with one request.
    """
    try:
        repo.complete()
    except GithubException as e:
        return e.status == 404
    except Exception:
        return False
    return False


NotFoundKind = Literal["repository", "file", "unconfirmed"]


def _classify_not_found(repo: Repository, ref: str | None, *, optional_repo: bool) -> NotFoundKind:
    """Decide what a contents 404 means.

    An optional fallback repository may itself be missing, which one repository
    request settles and which is the common case for organizations without a
    ``.github`` repository. A readable repository root proves the file is
    absent. Anything else stays unconfirmed and the caller fails closed.
    """
    if optional_repo and _repository_is_missing(repo):
        return "repository"
    if _can_read_repo_root(repo, ref):
        return "file"
    return "unconfirmed"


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
        not_found = _classify_not_found(repo, ref, optional_repo=optional_repo)
        if not_found == "unconfirmed":
            raise
        if not_found == "repository":
            logger.debug(
                "Optional policy repository %s was not found",
                repo_full_name,
                extra=operation.log_fields,
            )
        else:
            logger.debug(
                "Policy file %s was not found in %s",
                file_path,
                repo_full_name,
                extra=operation.log_fields,
            )
        return None
    # A list means the path is a directory, so there is no such file.
    return None if isinstance(content, list) else content.decoded_content.decode("utf-8")
