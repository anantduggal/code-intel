"""A type checker that was killed before it had answered: the next command asks it again, though nobody has edited a file."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.review.engine import review
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from pipeline.checker import TIER, native_program

pytestmark = [
    pytest.mark.skipif(native_program("python") is None, reason="pyrefly is not installed"),
    pytest.mark.skipif(sys.platform == "win32", reason="the program that is killed here is a shell script"),
]

SHOP = {
    "shop/cart.py": "class Cart:\n    def total(self): ...\n\n\nclass Box:\n    def total(self): ...\n",
    "shop/pay.py": "from shop.cart import Cart\n\n\ndef pay(carts: dict[str, list[Cart]]):\n    (carts['a'][0] or None).total()\n",
    "shop/more.py": "from shop.cart import Cart\n\n\ndef more(carts: list[list[Cart]]):\n    (carts[0][0] or None).total()\n",
}


@pytest.fixture
def killed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[bool], None]:
    """Whether the checker is killed as soon as it has started, as by a system that has no memory left."""
    program = tmp_path / "killed"
    program.write_text("#!/bin/sh\nkill -9 $$\n")
    program.chmod(0o755)
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")

    def switch(on: bool) -> None:
        monkeypatch.setattr(
            "pipeline.languages.python_checker.native_program", lambda language: program if on else native_program(language)
        )

    return switch


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path / "repo")
    for path, text in SHOP.items():
        repo.write(path, text)
    repo.commit("one")
    return repo


def _said_by_the_checker(graph: KnowledgeGraph) -> set[str]:
    return {e.source_id.split(":")[1] for e in graph.get_edges(EdgeType.CALLS) if e.metadata.get("resolution_tier") == TIER}


@pytest.mark.parametrize("before", ["the first build", "an update"])
def test_the_next_command_gives_the_healthy_graph_with_nothing_edited(tmp_path: Path, repo: Repo, killed, before: str) -> None:
    here, whole = tmp_path / "here" / "graph.db", tmp_path / "whole" / "graph.db"
    if before == "an update":
        killed(False)
        build(repo.path, here, incremental=False)
        assert _said_by_the_checker(load(here)) == {"pay", "more"}
        repo.write("shop/cart.py", SHOP["shop/cart.py"] + "\n\nLIMIT = 1\n")
        repo.commit("two")
    killed(True)
    build(repo.path, here, incremental=before == "an update")
    assert _said_by_the_checker(load(here)) == set()
    killed(False)
    assert "Graph is current" not in build(repo.path, here, incremental=True)
    build(repo.path, whole, incremental=False)
    assert _said_by_the_checker(load(here)) == {"pay", "more"}  # the files that nobody touched, too
    assert stored_db_diff(here, whole) == ""
    assert "Graph is current" in build(repo.path, here, incremental=True)  # and it is asked only until it has answered


def test_a_repository_with_typescript_beside_it(tmp_path: Path, repo: Repo, killed) -> None:
    """Its graph is joined from two: what the checker said of the Python half goes with it, and that it said nothing, too."""
    repo.write("web/app.ts", "export function show() {}\n")
    repo.commit("two")
    db = tmp_path / "graph" / "graph.db"
    killed(True)
    build(repo.path, db, incremental=False)
    assert load(db).unanswered == {"python"}
    killed(False)
    build(repo.path, db, incremental=True)
    assert _said_by_the_checker(load(db)) == {"pay", "more"}
    assert not load(db).unanswered and load(db).checked().keys() == SHOP.keys()


def test_a_review_keeps_no_graph_without_the_answer_for_the_next_one(tmp_path: Path, repo: Repo, killed) -> None:
    said = []
    for on in (True, False, False):
        killed(on)
        with SnapshotBuilder(repo.path, tmp_path / "cache") as builder:
            said.append((_said_by_the_checker(builder.at("HEAD").graph), len(list((tmp_path / "cache").glob("*.pickle")))))
    assert said == [(set(), 0), ({"pay", "more"}, 1), ({"pay", "more"}, 1)]


def test_a_review_whose_checker_is_killed_ends_each_time(tmp_path: Path, repo: Repo, killed) -> None:
    """The head's graph starts from the base's, so what a side says of the checker goes through both."""
    repo.write("shop/cart.py", SHOP["shop/cart.py"].replace("def total(self)", "def total(self, tax)", 1))
    repo.commit("two")
    said = []
    for on in (True, True, False):
        killed(on)
        report = review(repo.path, "HEAD~1..HEAD", cache_dir=tmp_path / "cache")
        assert report.context is not None
        said.append([_said_by_the_checker(side.snap.graph) for side in (report.context.bix, report.context.hix)])
    assert said == [[set(), set()], [set(), set()], [{"pay", "more"}, {"pay", "more"}]]


def test_a_review_takes_no_graph_that_was_made_without_the_checker(
    tmp_path: Path, repo: Repo, killed, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = []
    for switch in ("0", "1", "0"):
        monkeypatch.setenv("CODE_INTEL_CHECKER", switch)
        with SnapshotBuilder(repo.path, tmp_path / "cache") as builder:
            said.append(_said_by_the_checker(builder.at("HEAD").graph))
    assert said == [set(), {"pay", "more"}, set()]
