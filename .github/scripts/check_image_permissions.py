#!/usr/bin/env python3
r"""Confirm that the current user can't change the code it runs.

Run this inside the container image as the image's own user, without
``--read-only``, which would hide the ownership this checks::

    docker run --rm --cap-drop ALL --volume "$PWD:/src:ro" IMAGE \
        python -I -B /src/.github/scripts/check_image_permissions.py /app /opt/venv

It checks every file and directory under the given paths and the user's home
directory, and wherever links there lead. It prints the ones the user could
change, and exits non-zero if there are any or if it can't read a directory.
Standard library only, so it runs under any interpreter in the image.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path


def closest_existing(path: Path) -> Path:
    """Return a path, or its nearest parent that exists.

    A user who can write to that parent can create what's missing.
    """
    return next(place for place in (path, *path.parents) if place.exists())


def steps(path: Path, seen: set[Path]) -> Iterator[Path]:
    """Yield everything that decides what a path leads to.

    That's the path, each directory above it, and the same again for the target
    of any of those that is a link.

    Args:
        path: Where to start.
        seen: Places already yielded, which are skipped and added to.
    """
    pending = [path]
    while pending:
        path = pending.pop()
        for place in (path, *path.parents):
            if place in seen:
                continue
            seen.add(place)
            yield closest_existing(place)
            if place.is_symlink():
                pending.append(place.parent / place.readlink())


def reachable(roots: Iterable[Path]) -> set[Path]:
    """Return every path under the roots or behind a link there.

    The directories above each one are included, since a user who can write to
    any of them can replace the path.
    """
    found: set[Path] = set()
    seen: set[Path] = set()
    walked: set[Path] = set()
    pending = list(roots)
    while pending:
        path = pending.pop()
        found.update(steps(path, seen))
        directory = Path(os.path.realpath(path))  # Path.resolve() rejects loops before 3.13.
        if directory.is_dir() and directory not in walked:
            walked.add(directory)
            pending.extend(directory.iterdir())
    return found


def can_change(path: Path) -> bool:
    """Return whether the user can write to a path or give itself permission to."""
    return os.access(path, os.W_OK) or path.stat().st_uid == os.getuid()


def main(argv: list[str] | None = None) -> int:
    """Check the given directories and the current user's home directory."""
    parser = argparse.ArgumentParser(description="Find paths the current user can change.")
    parser.add_argument("roots", type=Path, nargs="+", help="directories that must be read-only")
    args = parser.parse_args(argv)

    if os.getuid() == 0:
        print("running as root; the image must select an unprivileged user", file=sys.stderr)
        return 1
    missing = [root for root in args.roots if not root.is_dir()]
    if missing:
        print("not a directory: " + ", ".join(map(str, missing)), file=sys.stderr)
        return 1

    paths = reachable([*args.roots, Path.home()])
    changeable = sorted(path for path in paths if can_change(path))
    if changeable:
        print(f"UID {os.getuid()} can change {len(changeable)} paths:", file=sys.stderr)
        for path in changeable[:20]:
            print(f"  {path}", file=sys.stderr)
        return 1

    print(f"UID {os.getuid()} can't change any of {len(paths)} paths")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
