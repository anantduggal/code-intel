"""One search of git for many names (code_intel/review/word_search.py)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph import KnowledgeGraph
from code_intel.review import data_sites, docs, snapshot, word_search
from code_intel.review.sources import WORKTREE
from code_intel.review.word_search import lines_naming, lines_with
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.hermetic_git import own_settings
from code_intel.tests.review_fixture import git

LINES = [
    "ab = a + a_b",
    "x.ab(1)",
    "caf\u00e9 = ab+\u00e9",
    "'ab'  # a",
    "abc = $x + y$x",
    "a.b(c)",
    "ab\r",
    "(ab|a)",
    "none of them: abd",
    "a.bc",
]
NAMES = ["a", "ab", "a_b", "abc", "$x", "b", "a.b", "absent"]
MANY = [f"name_{n}_{'x' * (n % 30)}" for n in range(3000)]  # more than one pattern can hold


@pytest.fixture
def project(tmp_path):
    write_repo(tmp_path, {"src/one.py": "\n".join(LINES) + "\n", "two.ts": "ab();\n", "bin.py": "ab\0ab\n"})
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "one")
    (tmp_path / "new.py").write_text("ab = 1\n")
    return tmp_path


def _each(folder: Path, name: str, options: list[str], commit: list[str]) -> set[tuple[str, int]]:
    said = subprocess.run(
        ["git", "grep", "-n", "-I", "-w", "-F", *options, "-e", name, *commit, "--", "*.py"], cwd=folder, capture_output=True, check=False
    ).stdout.decode()
    rows = [row.removeprefix("".join(f"{c}:" for c in commit)).split(":", 2) for row in said.split("\n") if row]
    return {(path, int(line)) for path, line, _ in rows}


@pytest.mark.parametrize("perl", [True, False])
@pytest.mark.parametrize("names", [("Cart", "Runner"), ("Cart", "Cart.add", "Runner", "café")])
def test_batched_locations_keep_exact_names_and_row_order(tmp_path, monkeypatch, perl, names):
    write_repo(tmp_path, {"one\n\nfile.py": "éCart Cart$Runner Cart Cart.add\n", "two.py": "Cart.add_all()\ncafé\nRunner\n"})
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "one")
    sha = git(tmp_path, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(word_search, "_knows_perl", lambda: perl)
    expected = {name: [(path, line) for path, line, _ in lines_with(tmp_path, sha, [name])] for name in names}
    searched, real_git = [], word_search.git

    def look(*args, **kwargs):
        searched.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(word_search, "git", look)
    assert word_search.locations_with(tmp_path, sha, names) == expected
    assert len(searched) == 1


@pytest.mark.parametrize(
    ("where", "perl"),
    [("a commit", True), ("a commit", False), ("the open folder", True), ("a folder that is no repository", False)],
)
def test_one_search_finds_the_lines_that_git_finds_for_each_name(project, monkeypatch, where, perl):
    """git tries every pattern on every line, so a pattern a name took minutes in a large project, and ended the review."""
    sha = git(project, "rev-parse", "HEAD").strip()
    head, options, commit = {
        "a commit": (sha, [], [sha]),
        "the open folder": (WORKTREE, ["--untracked"], []),
        "a folder that is no repository": (None, ["--no-index"], []),
    }[where]
    monkeypatch.setattr(word_search, "_knows_perl", lambda: perl)
    asked, real = [], word_search.git
    monkeypatch.setattr(word_search, "git", lambda folder, *args, **kw: asked.append(args) or real(folder, *args, **kw))
    for name in NAMES:
        alone = {(path, line) for path, line, _ in lines_with(project, head, [name], "*.py")}
        assert alone == _each(project, name, options, commit) and bool(alone) == (name != "absent"), name
    asked.clear()
    found = lines_with(project, head, [*NAMES, *MANY], "*.py")
    assert {(path, line) for path, line, _ in found} == set().union(*(_each(project, name, options, commit) for name in NAMES))
    assert len(asked) == 1 and asked[0].count("-e") < 10  # one search, and a pattern for hundreds of names
    by_name = lines_naming(project, head, [*NAMES, *MANY], "*.py")
    assert set(by_name) == {"a", "ab", "a_b", "abc", "$x", "b"} and by_name["$x"]["src/one.py"] == {5: LINES[4]}


@pytest.mark.parametrize("perl", [True, False], ids=["perl", "no perl"])
def test_what_many_names_begin_with_is_tried_once(project, monkeypatch, perl):
    """Apple's git does not compile a pattern of Perl's. It tried each of 1,150 names at each word of a project: one search took 100 seconds."""
    monkeypatch.setattr(word_search, "_knows_perl", lambda: perl)
    steps = ["z" * n for n in range(1, 300)]  # each begins the next: PCRE2 takes 250 brackets inside of each other
    longest = "l" * 2000
    text = [
        "Cart.add_all()",
        "Cart.add(1)",
        "Cart",
        "Carts",
        "caf\u00e9s",
        "caf\u00e9",
        "$xy",
        "$x",
        "zz",
        "z" * 299,
        "z" * 300,
        longest,
        longest + "l",
    ]
    (project / "all.txt").write_text("\n".join(text) + "\n")
    asked, real = [], word_search.git
    monkeypatch.setattr(word_search, "git", lambda folder, *args, **kw: asked.append(args) or real(folder, *args, **kw))
    found = lines_with(project, WORKTREE, ["Cart", "Cart.add", "Cart.add_all", "caf\u00e9", "$x", *steps, longest, *MANY], "*.txt")
    assert [text[line - 1] for _, line, _ in found] == [
        "Cart.add_all()",
        "Cart.add(1)",
        "Cart",
        "caf\u00e9",
        "$x",
        "zz",
        "z" * 299,
        longest,
    ]
    assert not perl or " ".join(asked[0]).count("name_") < 10  # of 3,000


@pytest.mark.parametrize(
    ("where", "whose"),
    [
        ("a commit", "the user's"),
        ("the open folder", "the project's"),
        ("the open folder", "the user's"),
        ("a folder that is no repository", "the user's"),
    ],
)
def test_git_s_setting_to_search_submodules_does_not_change_a_search(project, tmp_path_factory, monkeypatch, where, whose):
    """git refuses ``submodule.recurse`` beside ``--untracked``: a review of open edits ended, or went on without the callers."""
    head = {"a commit": git(project, "rev-parse", "HEAD").strip(), "the open folder": WORKTREE, "a folder that is no repository": None}[
        where
    ]
    before = lines_with(project, head, NAMES, "*.py")
    if whose == "the project's":
        git(project, "config", "submodule.recurse", "true")
    else:
        settings = tmp_path_factory.mktemp("home") / "gitconfig"
        settings.write_text(own_settings("[submodule]\n\trecurse = true\n"))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    assert str(snapshot.git(project, "config", "submodule.recurse")).strip() == "true"  # as the search starts git
    assert lines_with(project, head, NAMES, "*.py") == before != []


def test_a_review_of_open_edits_shows_the_callers_with_that_setting_on(project, monkeypatch):
    from code_intel.tests.test_review_issues import _codex_and_claude

    write_repo(project, {"cart.py": "def total(x):\n    return x\n", "use.py": "from cart import total\n\ntotal(1)\n"})
    git(project, "add", "-A")
    git(project, "commit", "-qm", "cart")
    git(project, "config", "submodule.recurse", "true")
    write_repo(project, {"cart.py": "def total(x):\n    return x + 1\n"})
    calls: list[dict] = []
    _codex_and_claude(monkeypatch, calls)
    done = CliRunner().invoke(cli, ["review", "--repo", str(project), "--backend", "codex"])
    assert done.exit_code in (0, 1), done.stderr
    assert "- use.py:3: total(1)" in calls[0]["prompt"]


@pytest.mark.parametrize("perl", [True, False], ids=["perl", "no perl"])
def test_a_name_does_not_hide_the_shorter_one_that_it_starts_with(project, monkeypatch, perl):
    monkeypatch.setattr(word_search, "_knows_perl", lambda: perl)
    (project / "guide.md").write_text("Cart.add_all takes many.\n")
    assert lines_with(project, WORKTREE, ["Cart", "Cart.add"], "*.md") == [("guide.md", 1, "Cart.add_all takes many.")]


def test_a_git_without_perl_patterns_finds_the_same(project, tmp_path_factory, monkeypatch):
    """Such a git ends a search by one with an error, and with it ended the review."""
    with_it = lines_with(project, WORKTREE, NAMES)
    real, folder = shutil.which("git"), tmp_path_factory.mktemp("bin")
    refuses = "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE"
    (folder / "git").write_text(
        f'#!/bin/sh\nfor a in "$@"; do [ "$a" = -P ] && {{ echo "{refuses}" >&2; exit 128; }}; done\nexec "{real}" "$@"\n'
    )
    (folder / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    word_search._knows_perl.cache_clear()
    try:
        assert not word_search._knows_perl() and lines_with(project, WORKTREE, NAMES) == with_it and with_it
    finally:
        word_search._knows_perl.cache_clear()


def test_the_searches_for_docs_and_for_fields_ask_once_for_all_names(project, monkeypatch):
    """Both had a pattern for each name of their own."""
    word_search._knows_perl()  # asked before, once for all searches
    (project / "guide.md").write_text("Call total_price first.\n")
    asked, real = [], word_search.git
    monkeypatch.setattr(word_search, "git", lambda folder, *args, **kw: asked.append(args) or real(folder, *args, **kw))
    names = ["total_price", *MANY[:60]]
    (passage,) = docs._repo_passages(project, "", names, docs._words(names))
    assert "Call total_price first." in str(passage)
    snap = snapshot.Snapshot("WORKTREE", WORKTREE, project, KnowledgeGraph(), ["new.py"], repo=project)
    assert data_sites._grep(snap, ["ab", *MANY[:60]]) == {"new.py": {1}, "src/one.py": {1, 2, 3, 4, 7, 8}}
    assert [args.count("-e") for args in asked] == [1, 1]


@pytest.fixture
def slow_git(monkeypatch):
    """A git that runs over its time in the command that is put in here."""
    real, slow = subprocess.run, set()

    def run(argv, *args, **kw):
        if argv[:1] == ["git"] and slow.intersection(argv):
            raise subprocess.TimeoutExpired(argv, 120)
        return real(argv, *args, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    return slow


@pytest.mark.parametrize("command", ["diff", "grep"])
def test_a_git_that_does_not_answer_ends_the_review_with_a_sentence(project, slow_git, command):
    write_repo(project, {"src/two.py": "def gone():\n    return 1\n", "src/three.py": "from src.two import gone\n\ngone()\n"})
    git(project, "add", "-A")
    git(project, "commit", "-qm", "two")
    (project / "src/two.py").write_text("")  # what still uses it is searched for
    word_search._knows_perl()  # asked before, once for all searches
    slow_git.add(command)
    done = CliRunner().invoke(cli, ["review", "--repo", str(project), "--no-model", "--no-cache"])
    assert done.exit_code == 2 and f"git {command} ran longer than 120 seconds" in done.stderr


def test_no_search_takes_a_git_that_does_not_answer_for_no_lines(project, slow_git):
    """The one for fields read every file by itself then, after twenty seconds, and said nothing."""
    word_search._knows_perl()
    snap = snapshot.Snapshot("WORKTREE", WORKTREE, project, KnowledgeGraph(), ["new.py"], repo=project)
    slow_git.add("grep")
    for search in (
        lambda: lines_naming(project, WORKTREE, ["ab"]),
        lambda: data_sites._grep(snap, ["ab"]),
        lambda: list(docs._repo_passages(project, "", ["ab"], docs._words(["ab"]))),
    ):
        with pytest.raises(snapshot.GitTooSlow, match="git grep ran longer than 120 seconds"):
            search()
    alone = snapshot.Snapshot("WORKTREE", WORKTREE, project, KnowledgeGraph(), ["new.py"], repo=None)
    assert data_sites._grep(alone, ["ab"]) is None and data_sites._scan(alone, ["ab"]) == {"new.py": {1}}  # no repository: read here


def test_a_git_that_does_not_answer_has_not_said_that_it_knows_no_perl_patterns(slow_git):
    word_search._knows_perl.cache_clear()
    slow_git.add("grep")
    with pytest.raises(snapshot.GitTooSlow):
        word_search._knows_perl()
    slow_git.clear()
    assert word_search._knows_perl()


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_of_a_file_whose_changes_the_user_hides_git_s_lines_are_found(project, flag):
    (project / "own.py").write_text("Cart = 1\n")
    git(project, "add", "own.py")
    git(project, "update-index", flag, "own.py")
    (project / "own.py").write_text("\n\nCart = 'my own password'\n")
    assert [row for row in lines_with(project, WORKTREE, ["Cart"]) if row[0] == "own.py"] == [("own.py", 1, "Cart = 1")]
    (project / "a\nb.py").write_text("Cart = 2\n")
    git(project, "add", "a\nb.py")
    git(project, "update-index", flag, "a\nb.py")
    (project / "a\nb.py").write_text("Cart = 'my own password'\n")
    assert [row for row in lines_with(project, WORKTREE, ["Cart"]) if row[0] == "a\nb.py"] == [("a\nb.py", 1, "Cart = 2")]
    (project / "own.py").unlink()  # as in a sparse checkout: not there, so not in the review
    assert not [row for row in lines_with(project, WORKTREE, ["Cart"]) if row[0] == "own.py"]
