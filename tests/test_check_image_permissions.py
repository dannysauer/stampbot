"""Tests for the check that the app user can't change the image's code."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/check_image_permissions.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_image_permissions", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def check(monkeypatch, tmp_path) -> ModuleType:
    """Load the script as an unprivileged user whose home directory is missing."""
    module = _load()
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    # The tests own every file they create, so stand in for root's ownership.
    monkeypatch.setattr(module, "can_change", lambda path: path.name.startswith("writable"))
    monkeypatch.setenv("HOME", str(tmp_path / "missing" / "home"))
    return module


@pytest.fixture
def app(tmp_path) -> Path:
    """Create a small application tree."""
    package = tmp_path / "app" / "package"
    package.mkdir(parents=True)
    (package / "module.py").touch()
    return tmp_path / "app"


def test_a_tree_the_user_cannot_change_passes(check, app, capsys):
    """Test the check covers the tree and the directory that would hold a missing home."""
    assert check.main([str(app)]) == 0
    # app, package, and module.py, plus the directories above app
    paths = 3 + len(app.parents)
    assert f"can't change any of {paths} paths" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["writable.py", "writable_directory"])
def test_a_changeable_path_fails_and_is_named(check, app, capsys, name):
    """Test one file or directory the user can change is enough to fail."""
    path = app / "package" / name
    path.mkdir() if name.endswith("directory") else path.touch()

    assert check.main([str(app)]) == 1
    assert str(path) in capsys.readouterr().err


@pytest.mark.parametrize(
    "target", ["writable/file.py", "writable/missing.py", "open/writable.py", "open"]
)
def test_a_link_to_something_changeable_fails(check, app, tmp_path, target):
    """Test a link can't hide a file, a missing file, or a directory the user controls."""
    for directory in ("writable", "open"):
        (tmp_path / directory).mkdir()
    (tmp_path / "writable" / "file.py").touch()
    (tmp_path / "open" / "writable.py").touch()
    (app / "link").symlink_to(tmp_path / target)

    assert check.main([str(app)]) == 1


def test_every_step_on_the_way_to_a_target_counts(check, app, tmp_path):
    """Test the user can't redirect a link in the middle, or swap a directory above."""
    target = tmp_path / "library" / "module.py"
    target.parent.mkdir()
    target.touch()
    (tmp_path / "writable").mkdir()
    (tmp_path / "writable" / "current").symlink_to(target)
    (app / "link").symlink_to(tmp_path / "writable" / "current")
    assert check.main([str(app)]) == 1

    (app / "link").unlink()
    (tmp_path / "writable" / "nested").mkdir()
    (tmp_path / "writable" / "nested" / "module.py").touch()
    (app / "link").symlink_to(tmp_path / "writable" / "nested" / "module.py")
    assert check.main([str(app)]) == 1


@pytest.mark.parametrize("is_root", [False, True], ids=["link target", "root argument"])
def test_a_directory_link_inside_a_path_is_followed(check, app, tmp_path, is_root):
    """Test the user can't redirect a directory in the middle of a path."""
    (tmp_path / "real" / "code").mkdir(parents=True)
    (tmp_path / "writable").mkdir()
    (tmp_path / "writable" / "current").symlink_to(tmp_path / "real")
    (tmp_path / "library").symlink_to(tmp_path / "writable" / "current")
    code = tmp_path / "library" / "code"
    (app / "link").symlink_to(code)

    assert check.main([str(code if is_root else app)]) == 1


def test_a_link_to_itself_ends(check, app):
    """Test a broken link chain is checked instead of followed forever."""
    (app / "link").symlink_to("link")
    assert check.main([str(app)]) == 0


def test_a_directory_met_through_a_link_is_still_searched(check, app):
    """Test a link to one file doesn't mark the rest of its directory as checked."""
    (app / "package" / "writable.py").touch()
    (app / "link").symlink_to(app / "package" / "module.py")
    (app / "loop").symlink_to(app)

    assert check.main([str(app)]) == 1


def test_an_unreadable_directory_fails(check, app, monkeypatch):
    """Test a directory that can't be listed stops the check instead of passing."""

    def refuse(_path):
        raise PermissionError("no")

    monkeypatch.setattr(Path, "iterdir", refuse)
    with pytest.raises(PermissionError):
        check.main([str(app)])


def test_a_changeable_home_directory_fails(check, app, tmp_path, monkeypatch, capsys):
    """Test the user's home directory is checked without being listed."""
    home = tmp_path / "writable_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    assert check.main([str(app)]) == 1
    assert str(home) in capsys.readouterr().err


def test_root_fails(check, app, monkeypatch, capsys):
    """Test running as root is refused instead of reported path by path."""
    monkeypatch.setattr(os, "getuid", lambda: 0)

    assert check.main([str(app)]) == 1
    assert "running as root" in capsys.readouterr().err


def test_missing_directory_fails(check, tmp_path, capsys):
    """Test a mistyped path can't pass by having nothing to check."""
    assert check.main([str(tmp_path / "nowhere")]) == 1
    assert "not a directory" in capsys.readouterr().err


def test_owning_a_file_counts_as_changing_it(tmp_path):
    """Test a read-only file still fails, because its owner can make it writable."""
    owned = tmp_path / "owned"
    owned.touch(mode=0o444)

    assert _load().can_change(owned)
