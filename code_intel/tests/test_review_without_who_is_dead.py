"""An agent hears where somebody from outside comes in, and never who is dead: that is for the checks. So a review that makes no checks does not look for it."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.graph import GraphReader, KnowledgeGraph
from code_intel.review import engine, flows, graph_tools, snapshot
from code_intel.review.certain import certain
from code_intel.review.start import altered, front
from code_intel.tests.conftest import GitRepo
from code_intel.tests.test_review_one_reader import _model, _run
from pipeline import dead_code

FILES = {
    "pyproject.toml": '[project]\nname = "shop"\nversion = "1"\n\n[project.scripts]\nship = "shop.ship:main"\npack = "shop.ship:pack"\n',
    "shop/__init__.py": "",
    "shop/ship.py": "import warnings\n\nfrom shop.cart import total\n\n\ndef main():\n    return total([1])\n\n\n"
    'def pack():\n    warnings.warn("use main", DeprecationWarning)\n    return total([2])\n',
    "shop/cart.py": "def total(items):\n    return sum(items)\n\n\ndef weigh(items):\n    return len(items)\n",
    "shop/left.py": "from shop.cart import weigh\n\n\ndef left(items):\n    return weigh(items)\n",
    "web/cart.ts": "export function total(items: number[]) {\n  return items.length;\n}\n\nfunction gone() {\n  return total([]);\n}\n",
}


@pytest.fixture
def shop(git_repo: Callable[[str], GitRepo]) -> GitRepo:
    """The change alters what a declared entry uses, and adds a function that nobody uses."""
    repo = git_repo("shop")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("a shop")
    repo.write(
        "shop/cart.py", FILES["shop/cart.py"].replace("sum(items)", "sum(items) or 0") + "\n\ndef forgotten(items):\n    return items\n"
    )
    repo.commit("a total is never empty")
    return repo


def _nobody_may_look(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dead_code, "_forward_bfs", lambda *_of: pytest.fail("somebody looks for who is dead"))


def _kept(cache: Path) -> dict[str, tuple[object, ...]]:
    """All that the cache holds, to compare; whether it says who is dead comes last."""
    found = {}
    for path in cache.glob("*.pickle"):
        with path.open("rb") as f:
            graph, *more = GraphReader(f).load()
        nodes = {i: (node.kind, node.file_path, node.metadata) for i, node in graph._nodes.items()}
        found[path.name] = nodes, [(e.source_id, e.target_id, e.type, e.confidence, e.metadata) for e in graph.iter_edges()], *more
    return found


def _status(graph: KnowledgeGraph, symbol: str) -> object:
    node = graph.get_node(symbol)
    assert node is not None
    return (node.metadata or {}).get("dead_status")


def test_each_way_in_has_the_reason_that_it_has_where_somebody_asks_who_is_dead(shop, monkeypatch):
    whole = snapshot.build_graph(shop.path, sorted(FILES))
    _nobody_may_look(monkeypatch)
    graph = snapshot.build_graph(shop.path, sorted(FILES), judged=False)
    said, asked = ({node.id: (node.metadata or {}).get("alive_reason", "") for node in each.iter_nodes()} for each in (graph, whole))
    assert said["shop/ship.py:main:Function"].startswith("alive_entry")
    # what the search finds in its second half begins otherwise, and one that is deprecated has none
    assert {i: why for i, why in said.items() if why} == {i: why for i, why in asked.items() if why.startswith("alive_")}
    assert not said["shop/ship.py:pack:Function"] and _status(whole, "shop/ship.py:pack:Function") == "deprecated"
    assert not any(key.startswith("dead_status") for node in graph.iter_nodes() for key in node.metadata or {})


def test_a_review_that_makes_no_checks_does_not_look_for_who_is_dead(shop, monkeypatch, capsys):
    """The agent waited for that before it was asked, up to 12 seconds in a large project, and nothing that it hears or that the terminal shows has any of it."""
    with monkeypatch.context() as patch:
        _nobody_may_look(patch)
        ask, seen = _model(json.dumps({"issues": []}), [(graph_tools.CHANGES, {})])
        assert "examined" not in _run(shop, patch, capsys, ask, "--no-checks") and "main" in seen["replies"][0]
    said = _run(shop, monkeypatch, capsys, ask)
    assert [found["symbol"] for found in said["examined"]["findings"] if found["rule"] == "new-dead-code"] == [
        "shop/cart.py:forgotten:Function"
    ]


@pytest.mark.parametrize("head", ["HEAD", snapshot.WORKTREE])
def test_an_agent_hears_the_same(shop, monkeypatch, tmp_path, head):
    if head == snapshot.WORKTREE:
        shop.write("shop/left.py", "def left(items):\n    return items\n")
    said = []
    for judged in (True, False):
        with monkeypatch.context() as patch:
            if not judged:
                _nobody_may_look(patch)
            with flows.graphs(shop.path, "HEAD~1", head, tmp_path / str(judged), judged=judged) as (report, _):
                ctx = report.context
                asked = [
                    ("context", {"symbol": ["main", "pack", "forgotten"]}),
                    ("callers", {"symbol": "total"}),
                    ("impact", {"symbol": "total"}),
                ]
                said.append([altered(ctx, front(ctx)), certain(ctx), *(graph_tools.answer(report, shop.path, *each) for each in asked)])
    assert said[0] == said[1] and "reached from" in said[0][0] and "main" in said[0][0], said[0][0]


def test_who_asks_who_is_dead_finds_it_out_once_and_no_graph_is_made_again(shop, monkeypatch, tmp_path):
    """A graph that does not say it is never taken for one that does."""
    cache, steps = tmp_path / "cache", list[str]()
    with monkeypatch.context() as patch:
        _nobody_may_look(patch)
        for _ in range(2):
            with flows.graphs(shop.path, "HEAD~1", "HEAD", cache, judged=False):
                assert [kept[-1] for kept in _kept(cache).values()] == [False, False]
    report = engine.review(shop.path, "HEAD~1..HEAD", cache_dir=cache, log=steps.append)
    assert [found.symbol for found in report.findings if found.rule == "new-dead-code"] == ["shop/cart.py:forgotten:Function"]
    assert not [step for step in steps if "refreshed" in step or "Full" in step], steps
    with flows.graphs(shop.path, "HEAD~1", "HEAD", tmp_path / "at once"):
        assert _kept(cache) == _kept(tmp_path / "at once") and all(kept[-1] for kept in _kept(cache).values())
    _nobody_may_look(monkeypatch)
    engine.review(shop.path, "HEAD~1..HEAD", cache_dir=cache)
    with flows.graphs(shop.path, "HEAD~1", "HEAD", cache, judged=False):  # and it stays known
        assert all(kept[-1] for kept in _kept(cache).values())


def test_a_kept_graph_that_does_not_say_it_is_the_start_for_one_that_does(shop, tmp_path):
    """The open files are those of the commit, and then one of them is edited."""
    with snapshot.SnapshotBuilder(shop.path, tmp_path) as builder:
        builder.at("HEAD", judged=False)
    dead = "shop/cart.py:forgotten:Function"
    for edited in (False, True):
        if edited:
            shop.write("shop/left.py", FILES["shop/left.py"].replace("weigh", "forgotten"))
        with snapshot.SnapshotBuilder(shop.path, tmp_path) as builder:
            assert (
                _status(builder.at(snapshot.WORKTREE).graph, dead) == "dead"
                and _status(builder.at(snapshot.WORKTREE, judged=False).graph, dead) is None
            )


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("head", ["HEAD", snapshot.WORKTREE, "a copy of the open files"])
def test_a_side_that_does_not_say_it_is_the_start_for_one_that_does(shop, monkeypatch, tmp_path, head, cached):
    """The other side of the review has the same files, so there is nothing else to work out. Who does not ask takes that graph as it is."""
    dead = "shop/cart.py:forgotten:Function"
    with snapshot.SnapshotBuilder(shop.path, tmp_path / "cache" if cached else None) as builder:
        half = [builder.at("HEAD", judged=False) for _ in range(1 + cached)][-1]
        if head not in ("HEAD", snapshot.WORKTREE):
            builder.keep_open_files()
            head = snapshot.WORKTREE
        with monkeypatch.context() as patch:
            patch.setattr(dead_code, "ways_in", lambda *_of: pytest.fail("what is there is worked out again"))
            same = builder.at(head, seed=half, judged=False)
        assert not half.judged and not same.judged and _status(same.graph, dead) is None
        whole = builder.at(head, seed=half)
        assert whole.judged and _status(whole.graph, dead) == "dead"
        base = [builder.at("HEAD") for _ in range(1 + cached)][-1]
        monkeypatch.setattr(dead_code, "ways_in", lambda *_of: pytest.fail("what is there is worked out again"))
        assert _status(builder.at(head, seed=base).graph, dead) == "dead"
