"""A type checker that was killed before it had answered: the next command asks it again, though nobody has edited a file."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.review.engine import review
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from pipeline import call_tracer, checker
from pipeline.checker import TIER, native_program
from pipeline.languages import python_checker

pytestmark = pytest.mark.skipif(native_program("python") is None, reason="pyrefly is not installed")

SHOP = {
    "shop/cart.py": "class Cart:\n    def total(self): ...\n\n\nclass Box:\n    def total(self): ...\n",
    "shop/pay.py": "from shop.cart import Cart\n\n\ndef pay(carts: dict[str, list[Cart]]):\n    (carts['a'][0] or None).total()\n",
    "shop/more.py": "from shop.cart import Cart\n\n\ndef more(carts: list[list[Cart]]):\n    (carts[0][0] or None).total()\n",
}


def _says(root: Path, files: Iterable[str], project: Iterable[str] = ()) -> python_checker.PythonAnswers:
    """What pyrefly says of these files, without its two seconds for each question: ``.total()`` is the one of the class that the
    file imports from shop/cart.py. What it really says, test_python_checker.py asks it."""
    cart = (root / "shop/cart.py").read_text().splitlines()
    places, digests = {}, {}
    for path in files:
        text = (root / path).read_text()
        taken = re.search(r"from shop\.cart import (\w+)", text)
        leads = checker.Declaration("shop/cart.py", cart.index(f"class {taken[1]}:") + 2, 8, f"{taken[1]}.total") if taken else None
        called = {(path, n, line.index("total")): [leads] for n, line in enumerate(text.splitlines(), 1) if leads and ").total()" in line}
        places |= called
        digests[path] = (text, repr(called))
    return python_checker.PythonAnswers(places, digests=digests)


@pytest.fixture
def killed(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Whether the checker is killed before it has answered, as by a system that has no memory left."""
    now = {"killed": False}
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    monkeypatch.setattr(python_checker, "ask", lambda *args: None if now["killed"] else _says(*args))
    return lambda on: now.update(killed=on)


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


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch, repo: Repo, killed) -> list[str]:
    """A word for each question to the checker. The repository has enough files for an update of two."""
    for n in range(9):
        repo.write(f"shop/beside{n}.py", f"N = {n}\n")
    repo.commit("beside")
    questions: list[str] = []
    real = python_checker.ask
    monkeypatch.setattr(python_checker, "ask", lambda *args: questions.append("asks") or real(*args))
    return questions


def _was_full(said: str) -> bool:
    return "falling back to full build" in said


def test_a_checker_that_never_answers_makes_no_update_a_full_build(tmp_path: Path, repo: Repo, killed, asked) -> None:
    here, whole = tmp_path / "here" / "graph.db", tmp_path / "whole" / "graph.db"
    killed(True)
    build(repo.path, here, incremental=False)
    for _ in range(2):
        asked.clear()
        assert not _was_full(build(repo.path, here, incremental=True))
        assert asked == ["asks"]
    repo.write("shop/more.py", SHOP["shop/more.py"] + "\n\ndef last(cart: Cart):\n    cart.total()\n")
    repo.write("shop/new.py", "from shop.more import last\n\n\ndef new():\n    last(None)\n")
    repo.commit("two")
    asked.clear()
    assert not _was_full(build(repo.path, here, incremental=True))
    assert asked == ["asks"]  # of the whole project, and not once more of the edited files alone
    build(repo.path, whole, incremental=False)
    assert stored_db_diff(here, whole) == "" and load(here).unanswered == {"python"}
    killed(False)
    build(repo.path, here, incremental=True)
    assert _said_by_the_checker(load(here)) >= {"pay", "more"}  # nobody has touched pay.py, and nothing was edited since


def test_beside_a_checker_that_never_answers_an_update_reads_the_edited_file_alone(
    tmp_path: Path, repo: Repo, killed, asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[str] = []
    real = call_tracer._extract_calls_from_file
    monkeypatch.setattr(call_tracer, "_extract_calls_from_file", lambda path, *more: read.append(path) or real(path, *more))
    db = tmp_path / "graph" / "graph.db"
    killed(True)
    build(repo.path, db, incremental=False)
    read.clear()
    repo.write("shop/beside0.py", "def beside(): ...\n")
    build(repo.path, db, incremental=True)
    assert read == ["shop/beside0.py"]


def test_one_answer_is_enough_for_the_whole_run(tmp_path: Path, repo: Repo, killed, asked, monkeypatch: pytest.MonkeyPatch) -> None:
    """It answers once, and would be killed if it was asked again."""
    db = tmp_path / "graph" / "graph.db"
    killed(True)
    build(repo.path, db, incremental=False)
    repo.write("shop/new.py", "from shop.more import more\n\n\ndef new():\n    more([])\n")
    (repo.path / "shop/pay.py").unlink()
    repo.commit("two")
    killed(False)
    real = python_checker.ask

    def once(*args):
        said = real(*args)
        killed(True)
        return said

    monkeypatch.setattr(python_checker, "ask", once)
    asked.clear()
    assert _was_full(build(repo.path, db, incremental=True))
    assert asked == ["asks"]
    assert _said_by_the_checker(load(db)) == {"more"} and not load(db).unanswered
    assert "Graph is current" in build(repo.path, db, incremental=True)


def test_a_file_that_is_saved_while_the_checker_answers_is_read_again(tmp_path: Path, repo: Repo, killed, asked, monkeypatch) -> None:
    """The full build reads a newer text than the one that the answer is about."""
    here, whole = tmp_path / "here" / "graph.db", tmp_path / "whole" / "graph.db"
    killed(True)
    build(repo.path, here, incremental=False)
    killed(False)
    real = python_checker.ask

    def and_somebody_saves(*args):
        said = real(*args)
        repo.write("shop/pay.py", "# pay\n" + SHOP["shop/pay.py"].replace("Cart", "Box"))
        return said

    with monkeypatch.context() as during:
        during.setattr(python_checker, "ask", and_somebody_saves)
        assert _was_full(build(repo.path, here, incremental=True))
    build(repo.path, here, incremental=True)
    build(repo.path, whole, incremental=False)
    assert stored_db_diff(here, whole) == ""
    pays = {e.target_id for e in load(here).get_edges(EdgeType.CALLS) if e.source_id.startswith("shop/pay.py")}
    assert pays == {"shop/cart.py:Box.total:Method"}


@pytest.mark.parametrize("change", ["another version", "switched on"])
def test_another_checker_than_the_one_that_was_asked_is_a_full_build(
    tmp_path: Path, repo: Repo, killed, asked, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    db = tmp_path / "graph" / "graph.db"
    killed(True)
    if change == "switched on":
        monkeypatch.setenv("CODE_INTEL_CHECKER", "0")
    build(repo.path, db, incremental=False)
    if change == "switched on":
        monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    else:
        monkeypatch.setattr(checker, "_version", lambda *_: "another")
    asked.clear()
    assert _was_full(build(repo.path, db, incremental=True))
    assert asked == ["asks"]
