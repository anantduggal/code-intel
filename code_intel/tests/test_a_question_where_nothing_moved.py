"""A question where nothing on the disk moved compares nothing, and it never says so where a whole comparison finds something."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.freshness import current, seen
from code_intel.freshness.ask import up_to_date
from code_intel.freshness.revisions import graph_dir
from code_intel.tests.differential import Repo, build
from pipeline import file_state
from pipeline.git_head import worktree_status


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for name, folder in {"XDG_CACHE_HOME": "cache", "XDG_CONFIG_HOME": "config", "HOME": "home"}.items():
        (tmp_path / folder / "git").mkdir(parents=True)
        monkeypatch.setenv(name, str(tmp_path / folder))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")  # the user's own settings count here
    (tmp_path / "home/.gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n[include]\n\tpath = more\n")
    repo = Repo(tmp_path / "repo")
    repo.write(".gitignore", ".code-intel/\nout/\n*.log\n")
    repo.write("shop/tax.py", "def rate():\n    return 1\n")
    repo.write("tool/main.go", "package main\n\nfunc main() {}\n")
    repo.commit("shop")
    repo.write("logs/a.log", "")
    repo.write("out/made.py", "made = 1\n")
    (repo.path / "empty/inner").mkdir(parents=True)
    return repo


def _same_time_and_size(repo: Repo) -> None:
    file = repo.path / "shop/tax.py"
    was = file.stat()
    file.write_text("def rate():\n    return 2\n")
    os.utime(file, ns=(was.st_atime_ns, was.st_mtime_ns))


def _changed_and_changed_back(repo: Repo) -> None:
    text = (repo.path / "shop/tax.py").read_text()
    repo.write("shop/tax.py", "")
    repo.write("shop/tax.py", text)


def _in(variable: str, path: str) -> Path:
    return Path(os.environ[variable], path)


CHANGES: dict[str, Callable[[Repo], object]] = {
    "a file, its time and size kept": _same_time_and_size,
    "a file, there and back in a moment": _changed_and_changed_back,
    "a file goes": lambda repo: (repo.path / "shop/tax.py").unlink(),
    "a file in a new folder": lambda repo: repo.write("shop/a/b.py", "b = 1\n"),
    "a file in an empty folder": lambda repo: repo.write("empty/inner/a.py", "a = 1\n"),
    "a file where git ignored all others": lambda repo: repo.write("logs/a.py", "a = 1\n"),
    "an ignored file is added": lambda repo: repo.git("add", "-f", "out/made.py"),
    "a folder ignores": lambda repo: repo.write("shop/.gitignore", "gift.py\n"),
    "the repository ignores": lambda repo: repo.write(".git/info/exclude", "gift.py\n"),
    "the user ignores": lambda repo: _in("XDG_CONFIG_HOME", "git/ignore").write_text("gift.py\n"),
    "a settings file that another names": lambda repo: _in("HOME", "more").write_text("[core]\n\tignoreCase = true\n"),
    "the user names another list": lambda repo: repo.git("config", "--global", "core.excludesFile", "~/list"),
    "a commit": lambda repo: repo.git("commit", "-q", "--allow-empty", "-m", "nothing"),
    "another branch": lambda repo: repo.git("switch", "-q", "-c", "other"),
    "settings of the build": lambda repo: repo.write(".code-intel.toml", "[exclude]\n"),
}


@pytest.mark.parametrize("change", CHANGES)
def test_every_change_that_can_count_is_seen(repo: Repo, tmp_path: Path, change: str) -> None:
    graph, file = tmp_path / "graph", repo.path / "shop/tax.py"
    graph.mkdir()
    state = file_state.file_state(file)
    look = seen.Look.at([repo.path], [repo.path / ".code-intel.toml"], graph)
    assert look is not None and state is not None
    look.note(graph, {file: state}, [], None, lambda certain: True, {}, set())
    repo.write("out/other.py", "")  # git looks into no folder that it ignores
    assert seen.what_is_left(graph) == {}
    CHANGES[change](repo)
    assert seen.what_is_left(graph) is None


@pytest.mark.parametrize("top_only", [False, True], ids=["exFAT", "the top of a FAT disk"])
def test_a_new_file_is_seen_where_a_folder_keeps_its_stamp(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, top_only: bool
) -> None:
    graph, real = tmp_path / "graph", seen._stamp
    graph.mkdir()

    def of_that_disk(path: str) -> list[int] | None:
        stamp = real(path)
        keeps_it = Path(path) == repo.path if top_only else os.path.isdir(path)
        return [*stamp[:2], 0, 1, 1] if stamp is not None and keeps_it else stamp

    monkeypatch.setattr(seen, "_stamp", of_that_disk)
    monkeypatch.setattr(os.path, "ismount", lambda path: Path(path) == repo.path)
    look = seen.Look.at([repo.path], [], graph)
    assert look is not None
    look.note(graph, {}, [], None, lambda certain: True, {}, set())
    assert seen.what_is_left(graph) == {}
    repo.write("gift.py", "a = 1\n")
    assert seen.what_is_left(graph) is None


def test_a_worktree_has_an_index_and_a_branch_of_its_own(repo: Repo, tmp_path: Path) -> None:
    side, graph = tmp_path / "side", tmp_path / "graph"
    graph.mkdir()
    repo.git("worktree", "add", "-q", "-b", "side", str(side))
    look = seen.Look.at([side], [], graph)
    assert look is not None
    look.note(graph, {}, [], None, lambda certain: True, {}, set())
    repo.git("commit", "-q", "--allow-empty", "-m", "elsewhere")
    assert seen.what_is_left(graph) == {}
    repo.git("-C", str(side), "commit", "-q", "--allow-empty", "-m", "here")
    assert seen.what_is_left(graph) is None


def _no_more_than_stamps(patch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("nothing moved")

    patch.setattr(subprocess, "Popen", refuse)
    patch.setattr("pipeline.languages.load_plugins", refuse)


@pytest.mark.parametrize("asked_for", [True, False], ids=["in the project", "in the user's cache"])
def test_a_question_starts_no_git_also_the_first_one_after_a_save(repo: Repo, monkeypatch: pytest.MonkeyPatch, asked_for: bool) -> None:
    db, file = repo.path / ".code-intel/graph.db", repo.path / "shop/tax.py"
    if asked_for:
        build(repo.path, db, incremental=False)

    def twice() -> Path:
        first = up_to_date(db)
        with monkeypatch.context() as patch:
            _no_more_than_stamps(patch)
            assert up_to_date(db) == first
        return first

    graphs = [twice()]
    file.write_text("def rate():\n    return 3\n")
    graphs.append(twice())
    file.with_suffix(".new").write_text("def rate():\n    return 4\n")
    file.with_suffix(".new").replace(file)
    graphs.append(twice())
    assert len(set(graphs)) == 3 and all(graph.is_relative_to(repo.path) == asked_for for graph in graphs)


def test_a_question_loads_no_language(repo: Repo) -> None:
    db = up_to_date(repo.path / ".code-intel/graph.db")
    assert seen.what_is_left(db.parent) == {}
    code = "import sys; from code_intel.freshness.ask import up_to_date; up_to_date(sys.argv[1]); print(*sys.modules, sep='\\n')"
    asked = [sys.executable, "-P", "-c", code, str(repo.path / ".code-intel/graph.db")]
    loaded = set(subprocess.run(asked, capture_output=True, text=True, check=True).stdout.split())
    assert "code_intel.freshness.seen" in loaded
    assert not loaded & {"pipeline.languages", "pipeline.fingerprint", "pipeline.checker", "code_intel.repo_config"}


def test_an_edit_that_no_question_waits_for_is_told_each_time_and_compared_once(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    db, file, said = repo.path / ".code-intel/graph.db", repo.path / "tool/main.go", list[str]()
    build(repo.path, db, incremental=False)
    before = file.read_text()
    file.write_text(before + "\nfunc more() {}\n")
    repo.write("tool/new.go", "package main\n")
    up_to_date(db, tell=said.append)
    with monkeypatch.context() as patch:
        _no_more_than_stamps(patch)
        up_to_date(db, tell=said.append)
    assert len(said) == 2 and said[0] == said[1] and "tool/main.go and 1 more" in said[0]
    file.write_text(before)
    (repo.path / "tool/new.go").unlink()
    up_to_date(db, tell=said.append)
    assert len(said) == 2


def test_a_new_file_that_cannot_be_read_is_told_until_it_is_mended(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    db, said = repo.path / ".code-intel/graph.db", list[str]()
    build(repo.path, db, incremental=False)
    repo.write("shop/new.py", "def new(:\n    return 1\n")
    graph = up_to_date(db, tell=said.append)
    with monkeypatch.context() as patch:
        _no_more_than_stamps(patch)
        assert up_to_date(db, tell=said.append) == graph
    assert len(said) == 2 and said[0] == said[1] and "shop/new.py cannot be read, line 1" in said[0]
    repo.write("shop/new.py", "def new():\n    return 1\n")
    assert up_to_date(db, tell=said.append) != graph and len(said) == 2


def test_a_folder_that_is_ignored_no_more_while_the_folders_are_looked_at(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """git was asked before, and the list has its new stamp when it is looked at."""
    db, ask, once = repo.path / ".code-intel/graph.db", seen._ruled_out, [True]

    def ruled_out(root: str, folders: list[str]) -> set[str]:
        said = ask(root, folders)
        if once:
            once.clear()
            repo.write(".gitignore", ".code-intel/\n*.log\n")
        return said

    monkeypatch.setattr(seen, "_ruled_out", ruled_out)
    build(repo.path, db, incremental=False)
    up_to_date(db)
    repo.write("out/new.py", "new = 1\n")
    assert not once and seen.what_is_left(graph_dir(db)) is None


@pytest.mark.parametrize(("path", "stays"), [("shop/gift.py", True), ("tool/gift.go", False)])
def test_a_file_that_comes_or_is_away_only_during_the_comparison(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, stays: bool
) -> None:
    """On a disk whose clock knows only seconds, so that no stamp tells it."""
    of_disk, of_file = seen._stamp, file_state.stamp
    monkeypatch.setattr(seen, "_stamp", lambda path: (s := of_disk(path)) and [*s[:3], *(at // 10**9 * 10**9 for at in s[3:])])
    monkeypatch.setattr(file_state, "stamp", lambda path: (s := of_file(path)) and (*s[:2], *(at // 10**9 * 10**9 for at in s[2:])))
    db, file, away = repo.path / ".code-intel/graph.db", repo.path / path, tmp_path / "away"
    build(repo.path, db, incremental=False)
    (away if stays else file).write_text("package main\n\nfunc gift() {}\n" if path.endswith(".go") else "gift = 1\n")
    compare = current.source_states

    def meanwhile(*args, **kwargs):
        if not stays:
            file.rename(away)
        found = compare(*args, **kwargs)
        away.rename(file)
        return found

    with monkeypatch.context() as patch:
        patch.setattr(current, "source_states", meanwhile)
        up_to_date(db)
    left = dict[str, str]()
    whole = current.matching_revision(repo.path, [graph_dir(db)], "", (), None, None, (), worktree_status(repo.path), left=left)
    assert whole is None or left
    assert seen.what_is_left(graph_dir(db)) is None
