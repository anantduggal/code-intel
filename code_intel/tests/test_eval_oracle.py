"""Tests for eval/oracle (impact compiler oracle) with a fake checker: no Node or pyright needed."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from eval.oracle import __main__ as oracle_cli
from eval.oracle.checkers.pyright import PYRIGHT_CONFIG, add_required_kwonly, parse_report
from eval.oracle.core import (
    SENTINEL_PREFIX,
    Diagnostic,
    GraphView,
    Row,
    Symbol,
    candidate_targets,
    load_targets,
    run_oracle,
    save_targets,
    score,
    scratch_copy,
    select_targets,
    targets_hash,
)
from pipeline.symbol_table import SymbolTable

pytestmark = pytest.mark.measuring

# ---------------------------------------------------------------------------
# Mutation (tree-sitter)
# ---------------------------------------------------------------------------


def _sym(name: str, line: int, end: int | None = None, kind: str = "Function", path: str = "m.py") -> Symbol:
    return Symbol(f"{path}:{name}:{kind}", name, kind, path, line, end or line + 1)


def _kwonly_required(src: str, fn_name: str, param: str) -> bool:
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_name:
            names = [a.arg for a in node.args.kwonlyargs]
            return param in names and node.args.kw_defaults[names.index(param)] is None
    return False


@pytest.mark.parametrize(
    "src",
    [
        "def f(a, b=1):\n    return a\n",
        "def f():\n    return 1\n",
        "def f(\n    a,\n    b,\n):\n    return a\n",
        "def f(a, *args):\n    return a\n",
        "def f(a, **kw):\n    return a\n",
        "def f(a, *args, b=2, **kw):\n    return a\n",
        "def f(*, k):\n    return k\n",
        "def f(a, /, b):\n    return a\n",
        "def f(a: int, *args: str, **kw: object) -> int:\n    return a\n",
        "def f(a,  # first\n      b):  # trailing\n    return a\n",
        "async def f(a):\n    return a\n",
    ],
)
def test_mutation_adds_required_kwonly_and_keeps_lines(src: str) -> None:
    out = add_required_kwonly(src, _sym("f", 1), "oracle_req_7")
    assert out is not None
    assert out.count("\n") == src.count("\n")
    assert _kwonly_required(out, "f", "oracle_req_7")


def test_mutation_finds_decorated_method_by_decorator_line() -> None:
    src = "class Cart:\n    @staticmethod\n    def total(items):\n        return 0\n\n    def add(self, p):\n        pass\n"
    out = add_required_kwonly(src, _sym("total", 2, 4, "Method"), "oracle_req_1")
    assert out is not None and _kwonly_required(out, "total", "oracle_req_1")
    out2 = add_required_kwonly(src, _sym("add", 6, 7, "Method"), "oracle_req_2")
    assert out2 is not None and _kwonly_required(out2, "add", "oracle_req_2")
    assert add_required_kwonly(src, _sym("missing", 6), "oracle_req_3") is None


# ---------------------------------------------------------------------------
# A tiny shop repo, its graph, and a fake checker
# ---------------------------------------------------------------------------

CART = textwrap.dedent(
    """\
    def price_of(product):
        return 10


    class Cart:
        def __init__(self):
            self.items = []

        def add(self, product):
            self.items.append(product)

        def total(self):
            return sum(price_of(p) for p in self.items)

        @property
        def size(self):
            return len(self.items)


    def countdown(n):
        return countdown(n - 1) if n else 0


    DEFAULT = price_of("widget")
    """
)
ORDERS = textwrap.dedent(
    """\
    from shop.cart import Cart, price_of


    def place_order(products):
        cart = Cart()
        for p in products:
            cart.add(p)
        return checkout(cart)


    def checkout(cart):
        return cart.total() + price_of("fee")


    def unused():
        return None
    """
)


def _git_repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / "shop").mkdir(parents=True)
    (repo / "shop" / "__init__.py").write_text("")
    (repo / "shop" / "cart.py").write_text(CART)
    (repo / "shop" / "orders.py").write_text(ORDERS)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_orders.py").write_text("from shop.orders import place_order\n\ndef test_it():\n    place_order([])\n")
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*g, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _node(path: str, name: str, kind: NodeKind, start: int, end: int, decorators: list[str] | None = None) -> Node:
    return Node(id=f"{path}:{name}:{kind}", name=name.split(".")[-1], kind=kind, file_path=path, start_line=start, end_line=end, decorators=decorators)


def _graph() -> KnowledgeGraph:
    c, o, t = "shop/cart.py", "shop/orders.py", "tests/test_orders.py"
    nodes = [
        Node(id=f"{c}:cart.py:File", name="cart.py", kind=NodeKind.FILE, file_path=c),
        Node(id=f"{o}:orders.py:File", name="orders.py", kind=NodeKind.FILE, file_path=o),
        Node(id=f"{t}:test_orders.py:File", name="test_orders.py", kind=NodeKind.FILE, file_path=t),
        _node(c, "price_of", NodeKind.FUNCTION, 1, 2),
        _node(c, "Cart", NodeKind.CLASS, 5, 17),
        _node(c, "Cart.__init__", NodeKind.METHOD, 6, 7),
        _node(c, "Cart.add", NodeKind.METHOD, 9, 10),
        _node(c, "Cart.total", NodeKind.METHOD, 12, 13),
        _node(c, "Cart.size", NodeKind.METHOD, 15, 17, ["property"]),
        _node(c, "countdown", NodeKind.FUNCTION, 20, 21),
        _node(o, "place_order", NodeKind.FUNCTION, 4, 8),
        _node(o, "checkout", NodeKind.FUNCTION, 11, 12),
        _node(o, "unused", NodeKind.FUNCTION, 15, 16),
        _node(t, "test_it", NodeKind.FUNCTION, 3, 4),
    ]
    g = KnowledgeGraph()
    for n in nodes:
        g.add_node(n)
    ids = {n.name if n.kind != NodeKind.FILE else n.file_path: n.id for n in nodes}
    calls = [
        ("total", "price_of", "import_resolved"),
        ("place_order", "add", "receiver_method"),
        ("place_order", "checkout", "same_file"),
        ("checkout", "total", "global_fuzzy"),  # a true caller
        ("unused", "price_of", "global_fuzzy"),  # a wrong edge
        ("countdown", "countdown", "same_file"),  # self-recursion
    ]
    for src, dst, tier in calls:
        g.add_edge(Edge(source_id=ids[src], target_id=ids[dst], type=EdgeType.CALLS, metadata={"resolution_tier": tier}))
    return g


class FakeChecker:
    """Reports every `name(` call of a mutated function (outside its own def line) as a missing-sentinel site."""

    name = "fake"
    version = "0"

    def __init__(self) -> None:
        self.seen: list[dict[str, str]] = []

    def available(self) -> bool:
        return True

    def mutate(self, source: str, symbol: Symbol, sentinel: str) -> str | None:
        return add_required_kwonly(source, symbol, sentinel)

    def check(self, scratch: Path) -> list[Diagnostic]:
        files = {p.relative_to(scratch).as_posix(): p.read_text() for p in scratch.rglob("*.py")}
        self.seen.append({k: hashlib.sha256(v.encode()).hexdigest() for k, v in files.items()})
        defs = {}
        for text in files.values():
            for m in re.finditer(rf"def (\w+)\([^)]*{SENTINEL_PREFIX}(\d+)", text):
                defs[m.group(1)] = int(m.group(2))
        out = []
        for rel, text in files.items():
            for i, line in enumerate(text.splitlines(), start=1):
                for name, idx in defs.items():
                    if re.search(rf"(?<!def )\b{name}\(", line):
                        out.append(Diagnostic(rel, i, idx))
        return out


@pytest.fixture
def shop(tmp_path: Path) -> tuple[Path, GraphView]:
    return _git_repo(tmp_path), GraphView.from_graph(_graph())


def _tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and ".git" not in p.parts:
            h.update(p.relative_to(root).as_posix().encode() + p.read_bytes())
    return h.hexdigest()


def test_enclosing_maps_calls_like_the_call_tracer(shop: tuple[Path, GraphView]) -> None:
    _, view = shop
    assert view.enclosing("shop/cart.py", 13).endswith(":Cart.total:Method")  # method beats class
    assert view.enclosing("shop/cart.py", 24) == "shop/cart.py:cart.py:File"  # module scope -> File node
    assert view.enclosing("shop/cart.py", 16).endswith(":Cart.size:Method")


def test_candidates_skip_tests_dunders_and_properties(shop: tuple[Path, GraphView]) -> None:
    _, view = shop
    names = {s.name for s in candidate_targets(view)}
    assert names == {"price_of", "add", "total", "countdown", "place_order", "checkout", "unused"}
    assert "test_it" in {s.name for s in candidate_targets(view, include_tests=True)}


def test_selection_is_stratified_and_reproducible(shop: tuple[Path, GraphView]) -> None:
    _, view = shop
    cands = candidate_targets(view)
    a = select_targets(cands, view, 4, seed=3)
    assert a == select_targets(cands, view, 4, seed=3)
    assert len(a) == 4 and targets_hash(a) == targets_hash(list(reversed(a)))
    strata = {(s.kind, bool(view.callers.get(s.id))) for s in a}
    assert {("Function", True), ("Method", True)} <= strata
    assert len(select_targets(cands, view, 100, seed=0)) == len(cands)


def test_run_scores_truth_against_graph_and_restores(shop: tuple[Path, GraphView], tmp_path: Path) -> None:
    repo, view = shop
    before = _tree_hash(repo)
    scratch = scratch_copy(repo, tmp_path / "scratch")
    clean = _tree_hash(scratch)
    targets = candidate_targets(view)
    checker = FakeChecker()
    res = run_oracle(scratch, targets, view, checker, lambda ids: {i: dict(view.callers.get(i, {})) for i in ids}, batch=3)

    assert res.checker_runs == 3  # 7 targets in batches of 3
    assert _tree_hash(scratch) == clean and _tree_hash(repo) == before  # restored; user tree untouched
    restored = {p.relative_to(scratch).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in scratch.rglob("*.py")}
    assert len(checker.seen) == 3 and all(snap != restored for snap in checker.seen)  # each run saw mutated files

    rows = {r.target.split(":")[1]: r for r in res.rows}
    assert set(rows["price_of"].truth) == {
        "shop/cart.py:Cart.total:Method",
        "shop/orders.py:checkout:Function",
        "shop/cart.py:cart.py:File",
    }
    assert set(rows["checkout"].truth) == {"shop/orders.py:place_order:Function"}
    assert set(rows["place_order"].truth) == {"tests/test_orders.py:test_it:Function"}  # callers in tests count

    m = score(res.rows)
    # truth pairs (self excluded): price_of 3, add 1, total 1, checkout 1, place_order 1 = 7
    # graph pairs: price_of {total, unused}, add {place_order}, total {checkout}, checkout {place_order} = 5, 4 true
    assert (m["recall"]["num"], m["recall"]["den"]) == (4, 7)
    assert (m["precision"]["num"], m["precision"]["den"]) == (4, 5)
    assert m["self_recursion"] == {"truth": 1, "pred": 1, "both": 1}
    assert m["zero_caller_rate"]["num"] == 1  # place_order: called by the test, graph has no caller
    assert m["per_tier"]["global_fuzzy"] == {"pred": 2, "confirmed": 1}
    assert m["recall"]["lo"] < m["recall"]["value"] < m["recall"]["hi"]


def test_batching_does_not_change_truth(shop: tuple[Path, GraphView], tmp_path: Path) -> None:
    repo, view = shop
    targets = candidate_targets(view)
    pred = lambda ids: {i: dict(view.callers.get(i, {})) for i in ids}  # noqa: E731
    one = run_oracle(scratch_copy(repo, tmp_path / "a"), targets, view, FakeChecker(), pred, batch=1)
    alln = run_oracle(scratch_copy(repo, tmp_path / "b"), targets, view, FakeChecker(), pred, batch=0)
    assert one.checker_runs == len(targets) and alln.checker_runs == 1
    assert [(r.target, r.truth) for r in one.rows] == [(r.target, r.truth) for r in alln.rows]


def test_score_handles_unconfirmed_and_not_mutated() -> None:
    rows = [
        Row("a", ["x"], {"x": "same_file"}),
        Row("b", [], {"y": "global_fuzzy"}),  # graph claims a caller the checker cannot see
        Row("c", [], {}, status="not_mutated"),
    ]
    m = score(rows)
    assert m["targets_scored"] == 2 and m["targets_not_mutated"] == 1
    assert m["precision"]["value"] == 0.5 and m["precision_observed"]["value"] == 1.0
    assert m["unconfirmed_targets"] == 1


def test_target_list_round_trip(shop: tuple[Path, GraphView], tmp_path: Path) -> None:
    _, view = shop
    targets = candidate_targets(view)
    save_targets(tmp_path / "t.json", targets, {"repo_sha": "abc"})
    assert load_targets(tmp_path / "t.json") == targets
    assert json.loads((tmp_path / "t.json").read_text())["hash"] == targets_hash(targets)


def test_parse_pyright_report(tmp_path: Path) -> None:
    report = {
        "generalDiagnostics": [
            {"file": str(tmp_path / "shop/orders.py"), "rule": "reportCallIssue", "message": 'Argument missing for parameter "oracle_req_4"', "range": {"start": {"line": 6, "character": 4}}},
            {"file": str(tmp_path / "shop/orders.py"), "rule": "reportCallIssue", "message": 'Arguments missing for parameters "oracle_req_1", "oracle_req_2"', "range": {"start": {"line": 9, "character": 4}}},
            {"file": str(tmp_path / "shop/orders.py"), "rule": "reportCallIssue", "message": 'Argument missing for parameter "x"', "range": {"start": {"line": 1, "character": 0}}},
            {"file": str(tmp_path / "shop/orders.py"), "rule": "reportAttributeAccessIssue", "message": "oracle_req_9", "range": {"start": {"line": 2, "character": 0}}},
            {"file": "/elsewhere/x.py", "rule": "reportCallIssue", "message": "oracle_req_5", "range": {"start": {"line": 0, "character": 0}}},
        ]
    }
    assert parse_report(report, tmp_path) == [
        Diagnostic("shop/orders.py", 7, 4),
        Diagnostic("shop/orders.py", 10, 1),
        Diagnostic("shop/orders.py", 10, 2),
    ]
    assert PYRIGHT_CONFIG["enableTypeIgnoreComments"] is False


def test_cli_writes_report(shop: tuple[Path, GraphView], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = shop
    (tmp_path / "g").mkdir()
    KnowledgeGraph.serialize(_graph(), SymbolTable(), tmp_path / "g" / "graph.pickle")
    monkeypatch.setattr(oracle_cli, "get_checker", lambda name, **kw: FakeChecker())
    out = tmp_path / "r.json"
    rc = oracle_cli.main(["--repo", str(repo), "--graph", str(tmp_path / "g"), "--targets", "5", "--save-targets", str(tmp_path / "t.json"), "--out", str(out), "--rows"])
    assert rc == 0
    rep = json.loads(out.read_text())
    assert rep["tool"] == "eval.oracle" and rep["targets"] == 5 and rep["via"] == "graph"
    assert rep["label_hash"] == json.loads((tmp_path / "t.json").read_text())["hash"]
    assert {"recall", "precision", "zero_caller_rate", "self_recursion", "per_tier"} <= set(rep["metrics"])
    assert len(rep["repo"]["sha"]) == 40 and rep["repo"]["dirty"] is False
    rc2 = oracle_cli.main(["--repo", str(repo), "--graph", str(tmp_path / "g"), "--targets-file", str(tmp_path / "t.json"), "--out", str(tmp_path / "r2.json")])
    assert rc2 == 0 and json.loads((tmp_path / "r2.json").read_text())["metrics"] == rep["metrics"]


@pytest.mark.skipif(
    os.environ.get("CODE_INTEL_ORACLE_PYRIGHT") != "1" or shutil.which("npx") is None,
    reason="opt-in: set CODE_INTEL_ORACLE_PYRIGHT=1 (downloads pyright through npx)",
)
def test_pyright_integration(shop: tuple[Path, GraphView], tmp_path: Path) -> None:
    from eval.oracle.checkers.pyright import PyrightChecker

    repo, view = shop
    targets = [s for s in candidate_targets(view) if s.name in ("price_of", "checkout")]
    res = run_oracle(scratch_copy(repo, tmp_path / "s"), targets, view, PyrightChecker(), lambda ids: {i: {} for i in ids})
    rows = {r.target.split(":")[1]: set(r.truth) for r in res.rows}
    assert rows["checkout"] == {"shop/orders.py:place_order:Function"}
    assert {"shop/cart.py:Cart.total:Method", "shop/orders.py:checkout:Function"} <= rows["price_of"]
