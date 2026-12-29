"""Tree-sitter gives what a search of a file finds in no fixed order: a graph must not depend on it."""

from __future__ import annotations

import random
import re
from pathlib import Path
from typing import Any

import pytest
import tree_sitter

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from pipeline import file_state
from pipeline._call_tracing.model import PY_LANGUAGE
from pipeline.frameworks.tsast import walk
from pipeline.syntax_search import captures
from pipeline.ts_parser import TS_LANGUAGE

FIELDS = [f"f{n}" for n in range(40)]
SECOND_CHAIN = "exports.c = exports.d = { g() { second(); } };\n"
FILES = {
    "chains.js": (
        "function first() {}\nfunction second() {}\n"
        "exports.a = exports.b = { f() { first(); } };\n"
        "exports.K = exports.L = class { run() { first(); } };\n"
    )
    + SECOND_CHAIN,
    "caller.js": "const lib = require('./chains');\nfunction use() { lib.a.f(); lib.b.f(); lib.c.g(); lib.d.g(); new lib.L().run(); }\n",
    "go.mod": "module shop.example\n\ngo 1.22\n",
    "shop.go": "package shop\nfunc buy() { pay(); pack() }\nfunc pay() {}\nfunc pack() {}\n",
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub fn order() { reserve(); ship(); }\nfn reserve() {}\nfn ship() {}\n",
    "shop.py": "class Many:\n    def __init__(self):\n"
    + "".join(f"        self.{f} = 1\n" for f in FIELDS)
    + "    def again(self):\n"
    + "".join(f"        self.{f} = 2\n" for f in FIELDS),
    "app.py": (
        "import os\nimport shop\nfrom shop import Many\n\n\ndef outer(x):\n    def one(): return two()\n    def two(): return x\n"
        "    def three(): return 1\n    return one()\n\n\ndef use(m: Many):\n    match m:\n        case Many(f1=1, f2=2): return m.f3\n"
        "        case Many(f3=1): return m.f4\n    for os in range(3): pass\n    return shop.Many().again()\n"
    ),
    "lib.ts": "".join(
        f"export function a{n}() {{ return b{n}() }}\nexport function b{n}() {{ function inner() {{ return a{n}() }} return inner() }}\n"
        for n in range(30)
    )
    + "let x = a1()\nx = a2()\nexport class Cart { size = 1; total() { return this.size } }\nObject.assign(Cart.prototype, { more() {} })\n",
    "use.ts": "import { a1, Cart } from './lib'\nimport * as lib from './lib'\n"
    "export function use() { let c = new Cart(); c = lib.a3(); return c.total() + a1() + lib.b2() }\n",
}


def _all_of(graph: KnowledgeGraph) -> tuple[list[Any], list[Any]]:
    edges = [(e.source_id, e.target_id, e.type.value, e.confidence, e.metadata) for e in graph.iter_edges()]
    return edges, [(n.id, n.start_line, n.end_line, n.decorators, n.metadata) for n in graph.iter_nodes()]


def test_the_graph_is_the_same_whatever_the_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = tree_sitter.QueryCursor.captures
    chance = random.Random(0)

    def permuted(cursor: tree_sitter.QueryCursor, node: tree_sitter.Node) -> dict[str, list[tree_sitter.Node]]:
        groups = raw(cursor, node)
        for nodes in groups.values():
            if seed is None:
                nodes.reverse()
            else:
                chance.shuffle(nodes)
        return groups

    graph = build_graph(tmp_path / "original", FILES)
    assert {"pay", "ship", "one", "a1"} <= {n.name for n in graph.iter_nodes()}
    expected = _all_of(graph)
    monkeypatch.setattr(tree_sitter.QueryCursor, "captures", permuted)
    for seed in (None, 0, 1, 2, 3):
        chance.seed(seed if seed is not None else 0)
        assert _all_of(build_graph(tmp_path / str(seed), FILES)) == expected


def test_removing_and_restoring_a_chain_agrees_with_a_fresh_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    repo = Repo(tmp_path / "repo")
    repo.write("caller.js", FILES["caller.js"])
    for i in range(8):
        repo.write(f"other{i}.js", f"exports.value = {i};\n")
    db = tmp_path / "updated" / "graph.db"
    for step, present in enumerate((True, False, True)):
        text = FILES["chains.js"]
        repo.write("chains.js", text if present else text.removesuffix(SECOND_CHAIN))
        repo.commit(f"step {step}")
        output = build(repo.path, db, incremental=step > 0)
        calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS)
        assert any(edge.target_id == "chains.js:second:Function" for edge in calls) == present
        if step:
            assert "Incremental build complete" in output
            fresh = tmp_path / f"fresh-{step}" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert stored_db_diff(db, fresh) == ""


def test_outer_before_inner_even_at_identical_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    root = tree_sitter.Parser(TS_LANGUAGE).parse(b"f(c)\ng(c)").root_node
    kinds = {"expression_statement", "call_expression"}
    expected = list(walk(root, kinds))
    assert [n.type for n in expected] == ["expression_statement", "call_expression"] * 2
    monkeypatch.setattr(tree_sitter.QueryCursor, "captures", lambda *_: {"n": expected[::-1]})
    assert list(walk(root, kinds, TS_LANGUAGE)) == expected


@pytest.mark.parametrize(
    ("language", "source", "kinds"),
    [
        (PY_LANGUAGE, b"with open(path) as file: pass\n", ("with_item", "as_pattern")),
        (TS_LANGUAGE, b"function f(a){if(a){g(a)", ("}", "}")),
    ],
)
def test_equal_spans_follow_the_tree(
    language: tree_sitter.Language, source: bytes, kinds: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tree_sitter.Parser(language).parse(source).root_node
    expected = list(walk(root, set(kinds)))
    assert tuple(n.type for n in expected) == kinds
    assert len({(n.start_byte, n.end_byte) for n in expected}) == 1
    monkeypatch.setattr(tree_sitter.QueryCursor, "captures", lambda *_: {"pair": expected[::-1]})
    assert captures(tree_sitter.Query(language, "_ @pair"), root)["pair"] == expected


def test_only_one_place_reads_unordered_captures() -> None:
    repo = Path(__file__).resolve().parents[2]
    calls = [
        path.relative_to(repo).as_posix()
        for package in ("pipeline", "code_intel")
        for path in (repo / package).rglob("*.py")
        for _ in re.finditer(r"\.captures\s*\(", path.read_text(encoding="utf-8"))
    ]
    assert calls == ["pipeline/syntax_search.py"]


def test_a_field_stands_where_the_class_names_it_first(tmp_path: Path) -> None:
    for time in range(5):
        graph = build_graph(tmp_path / str(time), FILES)
        fields = {n.name: (n.start_line, (n.metadata or {})["default"]) for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}
        assert {name: fields[name] for name in FIELDS} == {name: (line, "1") for line, name in enumerate(FIELDS, 3)}
