"""A prepared Git repository can be copied without sharing mutable state."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_intel.tests.conftest import GitRepo


def test_reopening_a_named_repository_keeps_its_history_and_local_config(git_repo) -> None:
    original = git_repo("work")
    original.write("a.py", "value = 1\n")
    head = original.commit("one")
    original.git("config", "test.marker", "local")
    original.write("a.py", "value = 2\n")
    original.git("add", "a.py")

    reopened = git_repo("work")
    assert reopened.path == original.path
    assert reopened.head() == head
    assert reopened.git("config", "--local", "test.marker") == "local"
    assert reopened.git("diff", "--cached", "--name-only") == "a.py"
    assert (reopened.path / "a.py").read_text() == "value = 2\n"


def test_copy_has_its_own_history_index_config_and_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = GitRepo(tmp_path / "start")
    base.write("a.py", "value = 1\n")
    head = base.commit("one")
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("copy started a child process"))
        first = GitRepo(tmp_path / "one", template=base)
        second = GitRepo(tmp_path / "two", template=base)

    first.git("config", "test.marker", "local")
    first.write("a.py", "value = 2\n")
    assert first.commit("two") != head
    first.write("staged", "only here")
    first.git("add", "staged")
    first.write("local", "untracked")
    first.write("a.py", "value = 3\n")
    assert first.git("diff", "--cached", "--name-only") == "staged"
    for other in (base, second):
        assert other.head() == head
        assert other.git("status", "--porcelain") == ""
        assert (other.path / "a.py").read_text() == "value = 1\n"
        assert "test.marker" not in other.git("config", "--local", "--list")
