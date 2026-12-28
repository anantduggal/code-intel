"""A question where nothing on the disk moved compares nothing, and it never says so where a whole comparison finds something."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from mcp.types import CallToolResult

from code_intel import cli as cli_module
from code_intel.commands import cli
from code_intel.db import GraphStore
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness import current, seen
from code_intel.freshness.ask import up_to_date
from code_intel.freshness.revisions import graph_dir, resolve_graph
from code_intel.git_settings import for_reading
from code_intel.skills import sites
from code_intel.tests.conftest import GitRepo as Repo
from code_intel.tests.differential import build, stored_db_diff
from code_intel.tests.hermetic_git import own_settings
from pipeline import file_state, scan
from pipeline.git_head import worktree_status


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed_repo) -> Repo:
    for name, folder in {"XDG_CACHE_HOME": "cache", "XDG_CONFIG_HOME": "config", "HOME": "home"}.items():
        (tmp_path / folder / "git").mkdir(parents=True)
        monkeypatch.setenv(name, str(tmp_path / folder))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")  # the user's own settings count here
    (tmp_path / "home/.gitconfig").write_text(own_settings("[user]\n\tname = t\n\temail = t@example.com\n[include]\n\tpath = more\n"))
    (tmp_path / "home/dotfiles").write_text("nothing\n")
    files = {
        ".gitignore": ".code-intel/\nout/\n*.log\n",
        "shop/tax.py": "def rate():\n    return 1\n",
        "tool/main.go": "package main\n\nfunc main() {}\n",
    }
    repo = committed_repo("repo", ("shop", files))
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
    "what the user's list leads to": lambda repo: _in("HOME", "dotfiles").write_text("gift.py\n"),
    "settings of the build": lambda repo: repo.write(".code-intel.toml", "[exclude]\n"),
}


@pytest.mark.parametrize("change", CHANGES)
def test_every_change_that_can_count_is_seen(repo: Repo, tmp_path: Path, change: str) -> None:
    graph, file = tmp_path / "graph", repo.path / "shop/tax.py"
    graph.mkdir()
    if change == "what the user's list leads to":
        _in("HOME", ".gitignore").symlink_to("dotfiles")
        repo.git("config", "--global", "core.excludesFile", "~/.gitignore")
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


@pytest.mark.parametrize("name", [".code-intel.toml", ".gitignore", "shop/.gitignore"])
def test_what_a_link_out_of_the_project_leads_to_is_not_opened(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Neither by a build for its note, nor by the question after it."""
    db, secret, opened, read = repo.path / ".code-intel/graph.db", tmp_path / "secret", list[str](), Path.read_bytes
    secret.write_text("[exclude]\n")
    (repo.path / name).unlink(missing_ok=True)
    (repo.path / name).symlink_to(secret)
    monkeypatch.setattr(Path, "read_bytes", lambda self: opened.append(os.path.realpath(self)) or read(self))
    build(repo.path, db, incremental=False)
    up_to_date(db)
    repo.write("shop/gift.py", "gift = 1\n")
    up_to_date(db)
    assert opened and os.path.realpath(secret) not in opened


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


def _refuse(*args: object, **kwargs: object) -> None:
    raise AssertionError("nothing moved")


def _no_more_than_stamps(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(subprocess, "Popen", _refuse)
    patch.setattr("pipeline.languages.load_plugins", _refuse)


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
    db, file, said = repo.path / ".code-intel/graph.db", repo.path / "tool/main.rs", list[str]()
    repo.write("tool/main.rs", "fn main() {}\n")
    repo.commit("rust")
    build(repo.path, db, incremental=False)
    before = file.read_text()
    file.write_text(before + "\nfn more() {}\n")
    repo.write("tool/new.rs", "fn new() {}\n")
    up_to_date(db, tell=said.append)
    with monkeypatch.context() as patch:
        _no_more_than_stamps(patch)
        up_to_date(db, tell=said.append)
    assert len(said) == 2 and said[0] == said[1] and "tool/main.rs and 1 more" in said[0]
    file.write_text(before)
    (repo.path / "tool/new.rs").unlink()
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


def _other_branch(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "side")
    repo.git("rm", "-q", "docs/ask.md")
    repo.write("docs/side.md", "`rate` on the side\n")
    repo.git("add", "docs/side.md")
    repo.git("commit", "-q", "-m", "side")


def _here_is_a_repository(repo: Repo) -> None:
    repo.git("init", "-q", "apart")


#: What can change which files of the project say `rate`, or what they say; by what lies there before.
SAYS: dict[str, tuple[Callable[[Repo], object], Callable[[Repo], object]]] = {
    "nothing": (lambda repo: None, lambda repo: None),
    "a text": (lambda repo: None, lambda repo: repo.write("docs/quiet.md", "now of `rate`\n")),
    "a file of code": (lambda repo: None, lambda repo: repo.write("shop/pay.py", "from shop.tax import rate\n\nrate()\n")),
    "a new text": (lambda repo: None, lambda repo: repo.write("docs/new.md", "`rate`\n")),
    "a new text in a new folder": (lambda repo: None, lambda repo: repo.write("more/docs/new.md", "`rate`\n")),
    "a text goes": (lambda repo: None, lambda repo: (repo.path / "docs/ask.md").unlink()),
    "the project ignores": (lambda repo: None, lambda repo: repo.write("docs/.gitignore", "loose.md\n")),
    "the repository ignores": (lambda repo: None, lambda repo: repo.write(".git/info/exclude", "loose.md\n")),
    "the user ignores": (
        lambda repo: repo.git("config", "--global", "core.excludesFile", "~/list"),
        lambda repo: _in("HOME", "list").write_text("loose.md\n"),
    ),
    "another branch": (lambda repo: None, _other_branch),
    "a commit": (lambda repo: None, lambda repo: (repo.git("add", "docs/loose.md"), repo.git("commit", "-q", "-m", "more"))),
    "a repository in a folder": (lambda repo: repo.write("apart/a.md", "`rate`\n"), _here_is_a_repository),
    "a repository in a folder is none any more": (
        lambda repo: (repo.write("apart/a.md", "`rate`\n"), _here_is_a_repository(repo)),
        lambda repo: (repo.path / "apart/.git").rename(repo.path.parent / "away"),
    ),
    "a new text in a submodule": (
        lambda repo: repo.git("-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(repo.path.parent / "sub"), "sub"),
        lambda repo: repo.write("sub/new.md", "`rate`\n"),
    ),
}


def _say_it(repo: Repo) -> set[str]:
    """The files that hold the word, by git's list as it is now, and a search that knows nothing of ours."""
    found = set[str]()
    for top in (repo.path, *(path.parent for path in repo.path.glob("*/.git") if path.is_file())):
        listed = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=top, check=True, capture_output=True, text=True)
        files = [top / name for name in listed.stdout.split("\0") if name]
        found |= {str(file.relative_to(repo.path)) for file in files if file.is_file() and "rate" in file.read_text()}
    return found


def _asks(repo: Repo, by: str) -> Callable[[], set[str]]:
    """Asks who uses `rate`, and gives the files that the answer names."""
    db = repo.path / ".code-intel/graph.db"
    server = create_mcp_server(db, repo_path=repo.path) if by == "the server" else None

    def ask() -> set[str]:
        if server is None:
            done = CliRunner().invoke(cli, ["callers", "rate", "--db", str(db), "--repo", str(repo.path)], env={"COLUMNS": "300"})
            assert done.exit_code == 0, done.output
            said = done.stdout
        else:
            answer = asyncio.run(server.call_tool("callers", {"symbol": "rate"}))
            blocks = answer.content if isinstance(answer, CallToolResult) else answer[0] if isinstance(answer, tuple) else answer
            said = "".join(getattr(block, "text", "") for block in blocks)
        files = (str(file.relative_to(repo.path)) for file in repo.path.rglob("*.*") if file.is_file())
        return {file for file in [*files, "docs/ask.md"] if not file.startswith((".git/", ".code-intel/")) and file in said}

    return ask


@pytest.fixture
def told(repo: Repo, committed_repo) -> Repo:
    committed_repo("sub", ("sub", {"a.md": "of a `rate`\n"}))
    repo.write("shop/cart.py", "from shop.tax import rate\n\n\ndef total():\n    return rate()\n")
    repo.write("docs/ask.md", "Ask for the `rate`.\n")
    repo.write("docs/quiet.md", "nothing\n")
    repo.commit("docs")
    repo.write("docs/loose.md", "`rate`, not committed\n")
    return repo


def _has_another_repository(repo: Repo) -> bool:
    """No look goes into one: there git is asked each time."""
    return any(inside.parent != repo.path for inside in repo.path.rglob(".git"))


@pytest.mark.parametrize("by", ["the server", "the command"])
@pytest.mark.parametrize("change", SAYS)
def test_a_question_for_a_word_starts_no_git_and_sees_each_change(
    told: Repo, monkeypatch: pytest.MonkeyPatch, change: str, by: str
) -> None:
    before, comes = SAYS[change]
    before(told)
    build(told.path, told.path / ".code-intel/graph.db", incremental=False)
    ask = _asks(told, by)
    assert ask() == _say_it(told)
    if not _has_another_repository(told):
        with monkeypatch.context() as patch:
            _no_more_than_stamps(patch)
            again = ask()
        assert again == _say_it(told)
    comes(told)
    assert ask() == _say_it(told)
    with monkeypatch.context() as patch:
        if not _has_another_repository(told):
            _no_more_than_stamps(patch)
        again = ask()
    assert again == _say_it(told)


def test_a_folder_that_is_called_as_the_second_repository_is_in_the_graph_keeps_its_files(
    told: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The graph has the files of ``--frontend`` below ``frontend/``, and the project can have such a folder of its own."""
    web, db = Repo(told.path.parent / "web"), str(told.path / ".code-intel/graph.db")
    web.write("a.ts", "export const price = 1\n")
    web.write("own.md", "nothing\n")
    web.commit("web")
    for path in ("frontend/own.md", "frontend/more.md"):
        told.write(path, "`rate`\n")
    built = CliRunner().invoke(cli, ["build", "--repo", str(told.path), "--frontend", str(web.path), "--db", db])
    assert built.exit_code == 0, built.output
    ask = _asks(told, "the server")
    assert ask() == _say_it(told) >= {"frontend/own.md", "frontend/more.md"}
    with monkeypatch.context() as patch:
        _no_more_than_stamps(patch)
        again = ask()
    assert again == _say_it(told)


@pytest.mark.parametrize("by", ["the server", "the command"])
def test_a_text_that_comes_while_a_question_runs_is_in_the_next_answer(told: Repo, monkeypatch: pytest.MonkeyPatch, by: str) -> None:
    build(told.path, told.path / ".code-intel/graph.db", incremental=False)
    ask, search, late = _asks(told, by), sites.search, told.path / "docs/late.md"
    ask()

    def meanwhile(*args, **kwargs):
        late.write_text("`rate`\n")
        return search(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sites, "search", meanwhile)
        ask()
    assert "docs/late.md" in ask()


def test_a_new_text_is_seen_where_a_folder_keeps_its_stamp(told: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """exFAT, and some disks of a network: there the note has the names in place of the stamp."""
    real = seen._stamp
    monkeypatch.setattr(seen, "_stamp", lambda path: [*s[:2], 0, 1, 1] if (s := real(path)) is not None and os.path.isdir(path) else s)
    build(told.path, told.path / ".code-intel/graph.db", incremental=False)
    ask = _asks(told, "the command")
    ask()
    with monkeypatch.context() as patch:
        _no_more_than_stamps(patch)
        again = ask()
    assert again == _say_it(told)
    told.write("docs/new.md", "`rate`\n")
    assert ask() == _say_it(told)


def _in_a_hook(repo: Repo, hook: str) -> None:
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
    run = f"'{sys.executable}' -P -c 'from code_intel.cli import cli; cli()' build --repo . --incremental"
    repo.write(f".git/hooks/{hook}", f"#!/bin/sh\n{run} > ../said.txt 2>&1\n")
    (repo.path / f".git/hooks/{hook}").chmod(0o755)


def _commits_a_part(repo: Repo) -> None:
    """As an editor does it, with a setting for this one command."""
    _in_a_hook(repo, "post-commit")
    repo.write("shop/cart.py", "from shop.tax import rate\n\n\ndef total():\n    return rate() + 1\n")
    repo.write("docs/quiet.md", "nothing yet\n")
    repo.git("add", "docs/quiet.md")
    repo.git("-c", "user.useConfigOnly=true", "commit", "-q", "-m", "part", "shop/cart.py")


def _merges(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "side")
    repo.write("shop/gift.py", "from shop.tax import rate\n\n\ndef gift():\n    return rate()\n")
    repo.git("add", "shop/gift.py")
    repo.git("commit", "-q", "-m", "gift")
    repo.git("switch", "-q", "main")
    _in_a_hook(repo, "post-merge")
    repo.git("merge", "-q", "--no-ff", "-m", "merge", "side")


def _updates(repo: Repo) -> None:
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
    repo.write("shop/gift.py", "from shop.tax import rate\n\n\ndef gift():\n    return rate()\n")
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=True)


def _is_the_first(repo: Repo) -> None:
    """In a project whose own list of what git ignores says nothing of the graph's folder, which is made here."""
    repo.write(".gitignore", "out/\n*.log\n")
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)


BUILDS: dict[str, tuple[Callable[[Repo], object], set[str]]] = {
    "a build": (_is_the_first, set()),
    "an update": (_updates, {"shop/gift.py"}),
    "an update in a hook, after a commit of a part": (_commits_a_part, set()),
    "an update in a hook, after a merge": (_merges, {"shop/gift.py"}),
}


@pytest.mark.parametrize("by", ["the server", "the command"])
@pytest.mark.parametrize("how", BUILDS)
def test_the_first_question_after_a_build_compares_nothing(told: Repo, monkeypatch: pytest.MonkeyPatch, how: str, by: str) -> None:
    build_it, more = BUILDS[how]
    build_it(told)
    with monkeypatch.context() as patch, for_reading() if by == "the server" else contextlib.nullcontext():  # as `serve` does
        patch.setattr(subprocess, "Popen", _refuse)
        patch.setattr(current, "matching_revision", _refuse)
        assert _asks(told, by)() == {"shop/tax.py", "shop/cart.py", "docs/ask.md", "docs/loose.md"} | more


def test_an_edit_while_a_build_runs_is_in_the_first_answer(told: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    db, stores = told.path / ".code-intel/graph.db", cli_module._build_into

    def edited_after_it_was_read(*args: Any, **kwargs: Any) -> Any:
        made = stores(*args, **kwargs)
        told.write("shop/gift.py", "from shop.tax import rate\n\n\ndef gift():\n    return rate()\n")
        return made

    with monkeypatch.context() as patch:
        patch.setattr(cli_module, "_build_into", edited_after_it_was_read)
        build(told.path, db, incremental=False)
    assert seen.what_is_left(graph_dir(db)) is None
    assert "shop/gift.py" in _asks(told, "the command")()


def test_no_build_fails_for_its_note(told: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The graph is there. What the note asks for can be gone by then, as the list of what is left out."""
    db, stores, left_out = told.path / ".code-intel/graph.db", cli_module._build_into, tmp_path / "left-out.txt"
    left_out.write_text("tool/\n")

    def gone_after_it_was_read(*args: Any, **kwargs: Any) -> Any:
        made = stores(*args, **kwargs)
        left_out.unlink()
        return made

    monkeypatch.setattr(cli_module, "_build_into", gone_after_it_was_read)
    asked = ["build", "--repo", str(told.path), "--db", str(db), "--exclude-file", str(left_out)]
    assert CliRunner().invoke(cli, asked, catch_exceptions=False).exit_code == 0
    assert GraphStore(resolve_graph(db)).is_readable() and not left_out.exists()


def test_an_update_that_a_question_starts_looks_at_the_disk_once(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    db, looks, at = repo.path / ".code-intel/graph.db", Counter[str](), seen.Look.at
    build(repo.path, db, incremental=False)
    repo.write("shop/tax.py", "def rate():\n    return 3\n")

    def counted(*args: Any) -> seen.Look | None:
        looks["taken"] += 1
        return at(*args)

    monkeypatch.setattr(seen.Look, "at", counted)
    up_to_date(db)
    assert looks["taken"] == 1


def test_the_update_of_a_question_works_with_the_files_as_the_question_saw_them(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """git was asked for the list three times, and each file for its state: to compare, to look for an older graph, to update."""
    db, lists, states = repo.path / ".code-intel/graph.db", Counter[str](), Counter[str]()
    build(repo.path, db, incremental=False)
    repo.write("shop/tax.py", "def rate():\n    return 3\n")
    listed, state_of = scan._listed, scan.file_state

    def state(path: Path, *stored: Any) -> Any:
        states[os.path.relpath(path, repo.path)] += 1
        return state_of(path, *stored)

    monkeypatch.setattr(scan, "_listed", lambda root: lists.update([str(root)]) or listed(root))
    monkeypatch.setattr(scan, "file_state", state)
    up_to_date(db)
    assert set(lists.values()) == {2}  # the second is of the note that is left for the next question
    assert states["shop/tax.py"] == 1 and max(states.values()) == 1


def test_an_edit_between_the_look_of_a_question_and_its_update_is_in_the_next_answer(told: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    db, stores = told.path / ".code-intel/graph.db", cli_module._build_into
    build(told.path, db, incremental=False)
    told.write("shop/tax.py", "def rate():\n    return 3\n")

    def edited_before(*args: Any, **kwargs: Any) -> Any:
        told.write("shop/tax.py", "def rate():\n    return 4\n\n\ndef twice():\n    return 2 * rate()\n")
        told.write("shop/gift.py", "from shop.tax import rate\n\n\ndef gift():\n    return rate()\n")
        return stores(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cli_module, "_build_into", edited_before)
        up_to_date(db)
    assert "shop/gift.py" in _asks(told, "the command")()
    build(told.path, fresh := told.path.parent / "fresh/graph.db", incremental=False)
    assert not stored_db_diff(resolve_graph(db), fresh)


class _Work:
    """What a question does: the rows it reads of files, and the places whose stamp it takes."""

    def __init__(self, patch: pytest.MonkeyPatch, repo: Repo) -> None:
        self.rows, self.stamps = list[str](), list[str]()
        query, of_note, of_file = GraphStore.query, seen._stamp, file_state.stamp

        def asked(store: GraphStore, sql: str, parameters: Mapping[str, Any] | None = None) -> list[tuple[Any, ...]]:
            self.rows += [sql] if "FileWords" in sql or "kind = 'File'" in sql else []
            return query(store, sql, parameters)

        patch.setattr(GraphStore, "query", asked)
        patch.setattr(seen, "_stamp", lambda path: self.stamps.append(os.path.relpath(path, repo.path)) or of_note(path))
        patch.setattr(file_state, "stamp", lambda path: self.stamps.append(os.path.relpath(path, repo.path)) or of_file(path))

    def twice(self) -> list[str]:
        """The files whose stamp was taken more than once."""
        return sorted(path for path, n in Counter(self.stamps).items() if n > 1 and not path.startswith((".git", "..", ".code-intel")))


def _settle(repo: Repo) -> None:
    """Every file as if it had been written a while ago: the stamp of a young one proves nothing."""
    for file in repo.path.rglob("*"):
        if file.is_file() and not {".git", ".code-intel"} & {*file.parts}:
            os.utime(file, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))


@pytest.fixture(params=["absolute", "relative"])
def served(told: Repo, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> tuple[Repo, Callable[..., str]]:
    """A server that has answered once, over files whose stamps count. It knows its graph by either kind of path."""
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    monkeypatch.setattr(seen, "CLOCK_TICK_NS", 0)
    told.write(
        "shop/more.py", "class Row:\n    def total(self):\n        return 2\n\n\nclass Col:\n    def total(self):\n        return 3\n"
    )
    _settle(told)
    db = told.path / ".code-intel/graph.db"
    build(told.path, db, incremental=False)
    monkeypatch.chdir(told.path)
    server = create_mcp_server(Path(".code-intel/graph.db") if request.param == "relative" else db, repo_path=told.path)

    def ask(tool: str, symbol: str) -> str:
        answer = asyncio.run(server.call_tool(tool, {"symbol": symbol}))
        blocks = answer.content if isinstance(answer, CallToolResult) else answer[0] if isinstance(answer, tuple) else answer
        return "".join(getattr(block, "text", "") for block in blocks)

    ask("callers", "rate")  # the first after a build compares, and writes the note
    ask("callers", "rate")
    return told, ask


def test_the_next_question_does_no_work_again(served: tuple[Repo, Callable[..., str]], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, ask = served
    with monkeypatch.context() as patch:
        work = _Work(patch, repo)
        said = ask("callers", "shop/cart.py:total:Function")  # another name
        assert "def total" not in said and (work.rows, work.twice()) == ([], [])
        ask("impact", "shop/cart.py:total:Function")
        assert work.rows == []
    with monkeypatch.context() as patch:
        work = _Work(patch, repo)
        ask("callers", "shop/cart.py:total:Function")
        ask("impact", "rate")
        assert work.rows == []


def test_a_name_of_several_symbols_takes_each_stamp_once(served: tuple[Repo, Callable[..., str]], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, ask = served
    with monkeypatch.context() as patch:
        work = _Work(patch, repo)
        assert "names 3 symbols, each under a heading of its own" in ask("impact", "total")
        assert "shop/cart.py" in work.stamps and "docs/ask.md" in work.stamps and work.twice() == []


def test_a_file_that_a_link_explains_whole_is_not_opened(served: tuple[Repo, Callable[..., str]], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, ask = served
    repo.write("shop/uses.py", "import shop.tax\n\n\ndef one():\n    return shop.tax.rate()\n\n\ndef two():\n    return shop.tax.rate()\n")
    _settle(repo)
    opened, view_of = list[str](), sites.view_of
    monkeypatch.setattr(sites, "view_of", lambda root, path, starts: opened.append(path) or view_of(root, path, starts))
    said = ask("impact", "rate")
    assert "- `one`:4 -- calls it directly" in said and "shop/uses.py" not in opened and "shop/cart.py" in opened, opened


def test_two_questions_at_a_time_share_what_is_kept(served: tuple[Repo, Callable[..., str]]) -> None:
    repo, _ = served
    with GraphStore(resolve_graph(repo.path / ".code-intel/graph.db")) as store:
        store.init_db(read_only=True)
        made, begin = list[int](), threading.Barrier(2)

        def make() -> object:
            made.append(1)
            time.sleep(0.05)
            return object()

        def ask() -> object:
            begin.wait()
            return store.once("one", make)

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.submit(ask), pool.submit(ask)
        assert first.result() is second.result() and made == [1]


def test_a_graph_without_revisions_that_is_written_over(told: Repo, tmp_path: Path) -> None:
    """What was kept of the graph before must not answer for the one that lies there now."""
    build(told.path, told.path / ".code-intel/graph.db", incremental=False)
    lone = tmp_path / "lone.db"
    shutil.copy(resolve_graph(told.path / ".code-intel/graph.db"), lone)
    server = create_mcp_server(lone, repo_path=told.path)

    def ask() -> str:
        answer = asyncio.run(server.call_tool("callers", {"symbol": "rate"}))
        return "".join(getattr(block, "text", "") for block in (answer.content if isinstance(answer, CallToolResult) else answer))

    assert "shop/pay.py" not in ask()
    told.write("shop/pay.py", "from shop.tax import rate\n\nrate()\n")
    build(told.path, told.path / ".code-intel/graph.db", incremental=True)
    lone.write_bytes(resolve_graph(told.path / ".code-intel/graph.db").read_bytes())
    assert "shop/pay.py" in ask()
