"""What a build read of a file tells later whether the file changed."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from pipeline.file_state import MISSING, FileState, file_state
from pipeline.fingerprint import BuildManifest, changed_beside, changed_sources, source_states
from pipeline.repo_files import LookedFor, RepoReads
from pipeline.scan import ScanContext

LATER = 10_000_000_000  # ten seconds, in nanoseconds


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "a.py"
    path.write_text("x = 1\n")
    return path


def _later(monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time_ns() + LATER
    monkeypatch.setattr("pipeline.file_state.time.time_ns", lambda: now)


def _state(path: Path, stored: FileState | None = None) -> FileState:
    state = file_state(path, stored)
    assert state is not None
    return state


def test_a_file_with_the_stored_stamp_is_not_read_again(source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _later(monkeypatch)
    stored = _state(source)

    def no_read(path: Path) -> bytes:
        raise AssertionError(f"{path} was read again")

    monkeypatch.setattr(Path, "read_bytes", no_read)
    assert file_state(source, stored) == stored


def test_the_stamp_of_a_file_just_written_is_not_trusted(source: Path) -> None:
    """On a coarse clock a second write in the same tick leaves the stamp as it was."""
    stored = _state(source)
    assert stored[:4] == (0, 0, 0, 0)
    source.write_text("x = 2\n")  # as long as before
    assert _state(source, stored).sha256 != stored.sha256


def test_a_file_written_again_with_the_same_text_did_not_change(source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _later(monkeypatch)
    stored = _state(source)
    os.utime(source, ns=(1, 1))
    now = _state(source, stored)
    assert now != stored
    assert changed_sources({"a.py": stored}, {"a.py": now}).is_empty


def test_an_edit_that_keeps_size_and_time_is_seen(source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _later(monkeypatch)
    stored, info = _state(source), source.stat()
    source.write_text("x = 2\n")
    os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert _state(source, stored).sha256 != stored.sha256


def test_a_link_has_the_state_of_its_target(source: Path) -> None:
    link = source.with_name("link.py")
    link.symlink_to("a.py")
    assert _state(link).sha256 == _state(source).sha256
    source.unlink()
    assert file_state(link) is None
    assert file_state(source.parent) is None  # a folder


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_a_file_that_could_not_be_read_is_read_again(source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _later(monkeypatch)
    source.chmod(0)
    stored = _state(source)
    source.chmod(0o644)
    assert not changed_sources({"a.py": stored}, {"a.py": _state(source, stored)}).is_empty


def test_the_manifest_says_whether_a_file_changed_since_the_build(tmp_path: Path) -> None:
    root, frontend = tmp_path / "root", tmp_path / "web"
    texts = {root / "a.py": "x = 1\n", root / "gone.py": "", root / "frontend/tool.py": "", frontend / "app.ts": "export {}\n"}
    for path, text in texts.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    paths = {
        "a.py": root / "a.py",
        "gone.py": root / "gone.py",
        "frontend/tool.py": root / "frontend/tool.py",
        "frontend/app.ts": frontend / "app.ts",
    }
    BuildManifest(
        "", "", "", 0, 0, repo_root=str(root), frontend_root=str(frontend), read_files={name: _state(path) for name, path in paths.items()}
    ).save(tmp_path)
    manifest = BuildManifest.load(tmp_path)
    assert manifest is not None
    assert [manifest.changed_since_build(name) for name in paths] == [False] * 4
    (root / "a.py").write_text("x = 2\n")
    (root / "gone.py").unlink()
    (frontend / "app.ts").write_text("export { x }\n")
    assert [manifest.changed_since_build(name) for name in paths] == [True, True, False, True]
    assert manifest.changed_since_build("never/read.py") is None
    assert BuildManifest("", "", "", 0, 0, repo_root=str(root)).changed_since_build("a.py") is None


@pytest.mark.parametrize("name", ["setup.py", "Cargo.toml"])
def test_a_file_that_git_starts_or_stops_to_ignore_changed(tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stage reads only the ones that git does not ignore, or walks them as sources. The file itself is old and stays as it
    is. One that git ignores is opened only when a stage read it. ``git add`` alone changes nothing."""

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    def states(stored: dict[str, FileState], read: bool = False) -> dict[str, FileState]:
        reads = RepoReads(LookedFor(names={name.casefold()}), states={tmp_path / name: file_state(tmp_path / name)} if read else {})
        return source_states(ScanContext(), tmp_path, None, False, reads, stored)

    git("init", "-q")
    rules = tmp_path / ".git" / "info" / "exclude"
    rules.write_text(f"{name}\n")
    (tmp_path / name).write_text("")
    _later(monkeypatch)
    ignored, unread = states({}, read=True), states({})
    rules.write_text("")
    held = states(ignored)
    git("add", name)
    assert states(held) == held
    git("rm", "-q", "--cached", name)
    rules.write_text(f"{name}\n")
    assert list(ignored) == list(held) == [name]
    assert ignored[name][:4] != (0, 0, 0, 0)  # its stamp is trusted
    assert changed_sources(ignored, held).added == [name]
    assert changed_sources(held, states(ignored)).removed == changed_sources(held, states(held)).removed == [name]
    assert states(ignored) == ignored and unread == states(unread) == states(held)
    assert unread[name][:4] == (0, 0, 0, 0) and ignored[name].sha256 not in unread[name].sha256
    assert changed_beside(ignored, held).is_empty and changed_beside(held, states(held)).is_empty
    assert changed_beside({"ui/tsconfig.json": MISSING}, {}).added == ["ui/tsconfig.json"]  # ui/ holds a file of git's now
    assert changed_beside(unread, ignored).modified == [name]
    assert changed_sources(ignored, states(held)).is_empty and changed_beside(ignored, states(held, read=True)).is_empty
