"""The suite must not read the developer's git config (see conftest.py)."""

from __future__ import annotations

import os
import subprocess


def test_global_config_is_empty() -> None:
    assert os.environ["GIT_CONFIG_GLOBAL"] == os.devnull
    out = subprocess.run(
        ["git", "config", "--global", "--list"], capture_output=True, text=True
    ).stdout
    assert out.strip() == ""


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
