"""The three tools of a reviewer that has no shell: they read one state of the project in git, and nothing else."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.review import backend
from code_intel.review import folder_tools as ft
from code_intel.review.linemap import git_diff
from code_intel.review.snapshot import WORKTREE
from code_intel.tests.hermetic_git import own_settings

SHOP = {
    "shop/cart.py": "def total(items):\n    return sum(items)\n",
    "shop/api.py": "from shop.cart import total\n\n\ndef checkout(cart):\n    return total(cart.items)\n",
    "tests/test_cart.py": "from shop.cart import total\n",
    "tests/__init__.py": "",
    "it's a name.txt": "caf\u00e9: total\n",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(params=["commit", "open folder"])
def head(request, tmp_path, git_repo) -> ft.Head:
    """The same project as a commit, and as new files that nobody has added yet."""
    repo = git_repo("tree")
    (tmp_path / "private").mkdir()
    (tmp_path / "private/token.txt").write_text("total(token)\n")
    repo.write("README.md", "The shop.\n")
    repo.commit("start")
    for name, text in SHOP.items():
        repo.write(name, text)
    (repo.path / "logo.png").write_bytes(b"\x89PNG\x00\x00total(")
    links = {"out": tmp_path / "private", "token": tmp_path / "private/token.txt", "up": "../private/token.txt", "same.py": "shop/cart.py"}
    for name, target in (links | {"code": "shop", "shop/back.py": "../code/api.py", "loop": "loop"}).items():
        (repo.path / name).symlink_to(target)
    (repo.path / "odd.c").write_bytes("one\x0c\ntwo\u2028still two\rand still\r\nthree\n".encode())
    repo.write("long.txt", "".join(f"line {n}\n" for n in range(1, 2001)))
    repo.write("wide.txt", "x" * 5000 + "\n")
    sha = repo.commit("shop") if request.param == "commit" else WORKTREE
    return backend.head_of(repo.path, sha, tmp_path / "new")


def test_nothing_outside_the_project_is_read_or_searched_also_not_behind_a_link(head, tmp_path):
    outside = tmp_path / "private/token.txt"
    for path in ("../private/token.txt", str(outside), "token", "up", "out/token.txt", "shop/../../private/token.txt", "out", ".", "loop"):
        assert ft.read(head, path).startswith("no file"), path
    assert "token)" not in ft.search(head, "total")
    for path in ("../private", str(outside.parent), "out", "token", ":/", ":(top)..", "shop/../../private"):
        assert "token)" not in ft.search(head, "total", path), path
    assert not {"token", "up", "out", "loop", "code"} & set(ft.files(head).splitlines())


def test_a_link_that_stays_inside_is_a_file_like_any_other(head):
    cart, api = (ft.read(head, name) for name in ("shop/cart.py", "shop/api.py"))
    assert ft.read(head, "same.py") == ft.read(head, "code/cart.py") == cart != api == ft.read(head, "shop/back.py")
    assert {"same.py", "shop/back.py"} <= set(ft.files(head).splitlines())


@pytest.mark.parametrize("path", ["same.py", "./same.py", "code", "code/", "code/cart.py", "sam*.py", "links", "links/far.py"])
def test_a_search_in_a_link_goes_where_it_leads(tmp_path, git_repo, path):
    """git searches no link, and a model names one: the list has it, and it can be read."""
    repo = git_repo("linked")
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n")
    repo.write("other.py", "total = 1\n")
    (repo.path / "links").mkdir()
    for name, to in {"same.py": "shop/cart.py", "code": "shop", "links/far.py": "../shop/cart.py", "links/out.py": "/etc/hosts"}.items():
        (repo.path / name).symlink_to(to)
    sha = repo.commit("links")
    for state in (sha, WORKTREE):
        head = backend.head_of(repo.path, state, tmp_path / state)
        assert ft.search(head, "total", path) == "shop/cart.py:1: def total(items):"
        assert ft.search(head, "total") == "other.py:1: total = 1\nshop/cart.py:1: def total(items):"  # each place once


def test_a_search_takes_what_a_model_writes_and_names_each_place(head):
    assert ft.search(head, r"\btotal\(").splitlines() == [
        "shop/api.py:5:     return total(cart.items)",
        "shop/cart.py:1: def total(items):",
    ]
    assert ft.search(head, r"(?<!def )total\(") == "shop/api.py:5:     return total(cart.items)"
    assert (
        ft.search(head, "total", "tests") == ft.search(head, "total", "*/test_*.py") == "tests/test_cart.py:1: from shop.cart import total"
    )
    assert ft.search(head, "caf\u00e9") == "it's a name.txt:1: caf\u00e9: total"
    assert ft.search(head, "no such text") == "nothing matches"
    assert "parenthesis" in ft.search(head, "total(")  # what is wrong with the pattern, so the model can write it anew
    assert ft.search(head, "--help") == "nothing matches"  # a pattern, never an option


def test_a_file_is_read_by_its_lines_and_the_list_takes_folders_and_patterns(head):
    assert ft.read(head, "shop/cart.py") == "1: def total(items):\n2:     return sum(items)"
    assert ft.read(head, "./shop/cart.py", first=2) == "2:     return sum(items)" == ft.read(head, "shop/cart.py", 2, 2)
    assert ft.read(head, "shop/cart.py", first=9) == "shop/cart.py has 2 lines"
    assert ft.files(head, "shop") == ft.files(head, "shop/") == "shop/api.py\nshop/back.py\nshop/cart.py"
    assert ft.files(head, "*/test_*.py") == "tests/test_cart.py" and "tests/__init__.py" in ft.files(head)
    assert ft.files(head, "nowhere") == "no file matches 'nowhere'"


def test_a_line_has_the_number_that_git_and_the_diff_give_it(head):
    """Python also ends a line at a form feed, a line separator or a lone carriage return."""
    assert [row[0] for row in ft.read(head, "odd.c").split("\n")] == ["1", "2", "3"]
    assert ft.read(head, "odd.c", first=3) == "3: three" == ft.search(head, "three").removeprefix("odd.c:").replace(":3:", "3:")
    assert ft.search(head, "still").startswith("odd.c:2: two")


def test_a_long_reply_is_cut_and_says_how_to_read_on(head):
    reply = ft.read(head, "long.txt").splitlines()
    assert len(reply) == ft.MAX_LINES + 1 and reply[-1] == "... 1200 more lines: read on with `first` (the file has 2000)"
    assert ft.read(head, "long.txt", first=801).startswith("801: line 801")
    assert ft.read(head, "wide.txt").endswith("... (4003 more characters)")
    assert ft.search(head, "line").splitlines()[-1] == "... 1200 more lines: narrow the pattern or name a folder"


def test_the_server_offers_the_three_tools_as_read_only_and_finds_the_same_files(head):
    listed = asyncio.run(ft.serve(head).list_tools())
    assert [t.name for t in listed] == list(ft.TOOLS) == ft.server(head)["enabled_tools"]
    for tool in listed:
        hints = tool.annotations
        assert hints is not None and hints.readOnlyHint and not hints.destructiveHint and not hints.openWorldHint, tool.name
    table = ft.server(head)
    show = "import sys; from code_intel.review import folder_tools as ft; print(ft.read(ft.Head.of(sys.argv[1:]), 'shop/cart.py'))"
    args = table["args"]
    assert isinstance(args, list) and isinstance(table["env"], dict)
    said = subprocess.run([sys.executable, "-P", "-c", show, *args[3:]], env=os.environ | table["env"], capture_output=True, text=True)
    assert said.stdout.strip() == ft.read(head, "shop/cart.py"), said.stderr


def test_the_open_folder_is_read_as_it_stands_and_git_is_left_as_it_was(tmp_path, git_repo):
    repo = git_repo("open")
    for name in ("kept.py", "edited.py", "gone.py", "hidden.py", "both.py", "staged.py"):
        repo.write(name, f"{name} = 1\n")
    repo.write(".gitignore", "secret.txt\n")
    repo.commit("start")
    _git(repo.path, "update-index", "--skip-worktree", "hidden.py")
    for name in ("edited.py", "hidden.py", "both.py", "staged.py", "secret.txt", "new file.py"):
        repo.write(name, f"{name} = 2\n")
    _git(repo.path, "add", "staged.py")
    _git(repo.path, "add", "-N", "new file.py")
    (repo.path / "gone.py").unlink()
    (repo.path / "inner").mkdir()  # a repository of its own without a commit: git add would end at it
    _git(repo.path / "inner", "init", "-q")
    (repo.path / "inner/x.py").write_text("x = 1\n")
    state = [_git(repo.path, *a) for a in (("status", "--porcelain"), ("ls-files", "-s", "-v"), ("count-objects", "-v"))]
    index = (repo.path / ".git/index").read_bytes()
    head = backend.head_of(repo.path, WORKTREE, tmp_path / "new")
    said = {name: ft.read(head, name) for name in ft.files(head).splitlines()}
    assert said == {
        ".gitignore": "1: secret.txt", "kept.py": "1: kept.py = 1", "edited.py": "1: edited.py = 2", "hidden.py": "1: hidden.py = 1",
        "both.py": "1: both.py = 2", "staged.py": "1: staged.py = 2", "new file.py": "1: new file.py = 2",
    }  # fmt: skip
    assert ft.search(head, "secret|x = 1") == ".gitignore:1: secret.txt"
    assert state == [_git(repo.path, *a) for a in (("status", "--porcelain"), ("ls-files", "-s", "-v"), ("count-objects", "-v"))]
    assert index == (repo.path / ".git/index").read_bytes()


@pytest.mark.parametrize("how", ["split index", "hook"])
def test_reading_the_open_folder_runs_no_hook_and_leaves_no_file_behind(tmp_path, git_repo, how):
    """Both come from the repository also when git works on a copy of the index."""
    repo = git_repo("own-ways")
    repo.write("a.py", "a = 1\n")
    if how == "split index":  # git then keeps most of the index in a second file, and writes a new one
        _git(repo.path, "config", "core.splitIndex", "true")
        _git(repo.path, "config", "splitIndex.maxPercentChange", "0")
    repo.commit("start")
    if how == "hook":
        hook = repo.path / ".git/hooks/post-index-change"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\ntouch hook-ran\n")
        hook.chmod(0o755)
    repo.write("a.py", "a = 2\n")
    repo.write("b.py", "b = 1\n")

    def everything() -> dict[str, bytes]:
        return {str(f.relative_to(repo.path)): f.read_bytes() for f in repo.path.rglob("*") if f.is_file()}

    before = everything()
    head = backend.head_of(repo.path, WORKTREE, tmp_path / "new")
    assert [ft.read(head, name) for name in ("a.py", "b.py")] == ["1: a = 2", "1: b = 1"]
    assert everything() == before


def test_the_diff_of_the_open_folder_runs_no_hook(git_repo):
    """git writes the index anew when only a file's time has changed, and calls the project's hook then."""
    repo = git_repo("own-hook")
    repo.write("a.py", "a = 1\n")
    repo.write("b.py", "b = 1\n")
    base = repo.commit("start")
    hook = repo.path / ".git/hooks/post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ntouch hook-ran\n")
    hook.chmod(0o755)
    repo.write("b.py", "b = 2\n")
    os.utime(repo.path / "a.py", (2e9, 2e9))
    assert [f.new_path for f in git_diff(repo.path, base, WORKTREE).files] == ["b.py"]
    assert not (repo.path / "hook-ran").exists()


def test_an_open_folder_in_the_middle_of_a_merge_is_read(tmp_path, git_repo):
    repo = git_repo("merge")
    repo.write("a.py", "a = 1\n")
    base = repo.commit("start")
    repo.write("a.py", "a = 2\n")
    repo.commit("ours")
    _git(repo.path, "checkout", "-q", "-b", "theirs", base)
    repo.write("a.py", "a = 3\n")
    repo.commit("theirs")
    assert subprocess.run(["git", "merge", "-q", "-"], cwd=repo.path, capture_output=True).returncode == 1
    assert "<<<<<<<" in ft.read(backend.head_of(repo.path, WORKTREE, tmp_path / "new"), "a.py")


@pytest.mark.parametrize("sha", ["HEAD", WORKTREE])
def test_a_folder_below_the_top_is_a_project_of_its_own(tmp_path, git_repo, sha):
    repo = git_repo("top")
    repo.write("app/a.py", "a = 1\n")
    repo.write("other.py", "other = 1\n")
    repo.commit("start")
    head = backend.head_of(repo.path / "app", _git(repo.path, "rev-parse", sha) if sha == "HEAD" else sha, tmp_path / "new")
    assert (ft.files(head), ft.read(head, "a.py"), ft.search(head, "= 1")) == ("a.py", "1: a = 1", "a.py:1: a = 1")
    assert ft.read(head, "../other.py").startswith("no file")


def test_tests_that_the_project_keeps_out_of_an_archive_and_large_files_as_pointers(tmp_path, git_repo):
    repo = git_repo("attributes")
    repo.write(".gitattributes", "tests export-ignore\n*.bin filter=lfs -text\n")
    repo.write("tests/test_a.py", "def test_a(): pass\n")
    repo.write("logo.bin", "version https://git-lfs.github.com/spec/v1\n")
    sha = repo.commit("start")
    for command in ("smudge", "clean", "process"):
        _git(repo.path, "config", f"filter.lfs.{command}", "false")  # as without a login, or without the program
    _git(repo.path, "config", "filter.lfs.required", "true")
    repo.write("logo.bin", "the large file itself\n")
    asked = [backend.head_of(repo.path, state, tmp_path / state) for state in (sha, WORKTREE)]
    assert [ft.read(head, "tests/test_a.py") for head in asked] == ["1: def test_a(): pass"] * 2
    assert [ft.read(head, "logo.bin") for head in asked] == ["1: version https://git-lfs.github.com/spec/v1", "1: the large file itself"]


def test_a_commit_beside_the_review_changes_nothing_that_it_reads(tmp_path, git_repo):
    repo = git_repo("beside")
    repo.write("a.py", "a = 1\n")
    sha = repo.commit("start")
    repo.write("a.py", "a = 2\n")
    heads = [backend.head_of(repo.path, state, tmp_path / state) for state in (sha, WORKTREE)]
    repo.write("a.py", "a = 3\n")
    repo.write("b.py", "b = 3\n")
    repo.commit("beside")
    assert [(ft.files(head), ft.read(head, "a.py"), ft.search(head, "= .")) for head in heads] == [
        ("a.py", "1: a = 1", "a.py:1: a = 1"),
        ("a.py", "1: a = 2", "a.py:1: a = 2"),
    ]


def test_a_repository_of_another_user_that_git_is_told_to_trust_is_read(tmp_path, git_repo, monkeypatch):
    """As in a container of a CI service: the tools read git without the user's settings, so without that one, too."""
    repo = git_repo("theirs")
    repo.write("a.py", "a = 1\n")
    sha = repo.commit("start")
    (tmp_path / "gitconfig").write_text(own_settings(f"[safe]\n\tdirectory = {repo.path}\n"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    head = backend.head_of(repo.path, sha, tmp_path / "new")
    assert ft.read(head, "a.py") == "1: a = 1" and ft.search(head, "a") == "a.py:1: a = 1"
