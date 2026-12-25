"""The suite must not read the developer's git config (see conftest.py)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from code_intel.tests.hermetic_git import own_settings


def test_no_setting_of_the_developer_is_read() -> None:
    out = subprocess.run(["git", "config", "--global", "--includes", "--list"], capture_output=True, text=True).stdout
    assert out.splitlines() == ["maintenance.auto=false", "gc.auto=0"]


@pytest.mark.parametrize("own", [False, True], ids=["as all tests have it", "with settings of its own"])
def test_a_commit_starts_nothing_behind_it(git_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: bool) -> None:
    repo = git_repo("shop")
    if own:
        (tmp_path / "gitconfig").write_text(own_settings("[core]\n\tquotePath = false\n"))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
        monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    repo.write("shop.py", "PRICE = 1\n")
    repo.git("add", "-A")
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(tmp_path / "trace"))  # git's own list of what it runs
    repo.git("commit", "-q", "-m", "a price")
    events = [json.loads(line) for line in (tmp_path / "trace").read_text().splitlines()]
    assert [event["argv"][1] for event in events if event["event"] == "start"] == ["commit"]


def test_no_test_names_an_empty_file_for_these_settings() -> None:
    """Git's defaults hold there, and one of them is a process more behind each commit. The file can stand on the next line."""
    empty = re.compile(r"GIT_CONFIG_GLOBAL(?:.*|\W+)(?:(?:os\.)?devnull|/dev/null)|\bgit_env\(")  # the last: what code-intel itself reads git with
    files = [path for path in Path(__file__).parent.rglob("*.py") if path != Path(__file__)]
    assert files and [path.name for path in files if empty.search(path.read_text())] == []


def test_a_new_repository_has_the_folders_of_git_and_no_example_hooks(git_repo) -> None:
    git_folder = git_repo("shop").path / ".git"
    assert list((git_folder / "hooks").iterdir()) == []
    assert (git_folder / "info/exclude").read_text() == ""


def test_commit_works_without_user_config(git_repo) -> None:
    repo = git_repo("shop")
    repo.write("orders/models.py", "class Order:\n    pass\n")
    sha = repo.commit("add orders")
    assert len(sha) == 40
    assert repo.git("log", "-1", "--format=%an <%ae>") == "Test User <test@example.com>"


def test_git_repo_helper_tracks_moves_and_removals(git_repo) -> None:
    repo = git_repo("shop")
    repo.write("cart/cart.py", "def total():\n    return 0\n")
    repo.write("cart/old.py", "X = 1\n")
    repo.commit("init")
    repo.move("cart/cart.py", "checkout/cart.py")
    repo.remove("cart/old.py")
    repo.commit("move and remove")
    files = repo.git("ls-files").splitlines()
    assert files == ["checkout/cart.py"]
