"""Bare-metal file browser: the host filesystem is the browser root.

Paths display as real host paths; ``/a0`` stays accepted as input for old links
and settings, but it maps onto the install directory.
"""
from pathlib import Path
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers.file_browser import FileBrowser


@pytest.fixture()
def workdir(tmp_path, monkeypatch):
    outside = tmp_path / "workspace"
    (outside / "sub").mkdir(parents=True)
    (outside / "note.md").write_text("hello", encoding="utf-8")
    (outside / "sub" / "inner.txt").write_text("inner", encoding="utf-8")

    from helpers import runtime, settings

    real_settings = settings.get_settings()
    monkeypatch.setattr(runtime, "is_local_runtime", lambda: True)
    monkeypatch.setattr(
        settings, "get_settings", lambda: {**real_settings, "workdir_path": str(outside)}
    )
    return outside


def test_host_filesystem_is_the_root(workdir):
    browser = FileBrowser()
    assert browser._roots() == [Path("/")]

    listing = browser.get_files("/")
    assert listing.get("error") is None
    assert listing["current_path"] == "/"
    assert listing["parent_path"] == ""
    names = {entry["name"] for entry in listing["entries"]}
    assert {"etc", "home", "tmp"} <= names


def test_external_workdir_is_browsable(workdir):
    browser = FileBrowser()
    assert browser.workdir_root == workdir.resolve()

    listing = browser.get_files(str(workdir))
    assert listing.get("error") is None
    assert listing["current_path"] == str(workdir.resolve())
    names = {entry["name"] for entry in listing["entries"]}
    assert {"note.md", "sub"} <= names

    sub = next(entry for entry in listing["entries"] if entry["name"] == "sub")
    assert Path(sub["path"]).is_absolute()
    nested = browser.get_files(sub["path"])
    assert nested.get("error") is None
    assert [entry["name"] for entry in nested["entries"]] == ["inner.txt"]


def test_install_base_displays_host_paths(workdir):
    browser = FileBrowser()
    listing = browser.get_files("/a0/usr")
    assert listing.get("error") is None
    assert listing["current_path"] == str((PROJECT_ROOT / "usr").resolve())


def test_any_host_directory_is_listable(workdir):
    browser = FileBrowser()
    for path in ("/etc", "/home", str(workdir.parent), f"{workdir}/../.."):
        listing = browser.get_files(path)
        assert listing.get("error") is None, path
        assert listing["current_path"] == str(Path(path).resolve()), path


def test_file_operations_work_inside_the_workdir(workdir):
    browser = FileBrowser()
    target = str(workdir / "written.txt")

    assert browser.save_text_file(target, "data") is True
    assert (workdir / "written.txt").read_text(encoding="utf-8") == "data"

    assert browser.create_folder(str(workdir), "created") is True
    assert (workdir / "created").is_dir()

    assert browser.delete_file(target) is True
    assert not (workdir / "written.txt").exists()


def test_writes_outside_the_install_are_allowed(workdir, tmp_path):
    browser = FileBrowser()
    target = tmp_path / "outside" / "file.txt"
    target.parent.mkdir()
    assert browser.save_text_file(str(target), "hello") is True
    assert target.read_text(encoding="utf-8") == "hello"
