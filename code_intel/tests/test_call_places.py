"""The labels of eval/oracle/call_places.py on a small hand-made graph, and the Rust call-place lister."""

from __future__ import annotations

import pytest
import tree_sitter_rust
from tree_sitter import Language, Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from eval.oracle.call_places import GraphIndex, judge_links, label
from eval.oracle.rust_sites import places

pytestmark = pytest.mark.measuring


def _node(nid: str, name: str, kind: NodeKind, file: str, start: int, end: int) -> Node:
    return Node(id=nid, name=name, qualified_name=nid, kind=kind, file_path=file, start_line=start, end_line=end)


@pytest.fixture
def index() -> GraphIndex:
    g = KnowledgeGraph()
    g.add_node(_node("a:File", "a.ts", NodeKind.FILE, "a.ts", 0, 0))
    g.add_node(_node("b:File", "b.ts", NodeKind.FILE, "b.ts", 0, 0))
    g.add_node(_node("a.ts:f:Function", "f", NodeKind.FUNCTION, "a.ts", 1, 9))
    g.add_node(_node("b.ts:C:Class", "C", NodeKind.CLASS, "b.ts", 1, 20))
    g.add_node(_node("b.ts:C.m:Method", "C.m", NodeKind.METHOD, "b.ts", 2, 4))
    g.add_node(_node("b.ts:C.n:Method", "C.n", NodeKind.METHOD, "b.ts", 5, 6))
    g.add_node(_node("b.ts:g:Function", "g", NodeKind.FUNCTION, "b.ts", 30, 31))
    call = EdgeType.CALLS
    g.add_edge(Edge(source_id="a.ts:f:Function", target_id="b.ts:C.m:Method", type=call, confidence=0.8, metadata={"call_line": 3}))
    g.add_edge(Edge(source_id="a.ts:f:Function", target_id="b.ts:C.n:Method", type=call, confidence=0.5, metadata={"call_line": 4}))
    g.add_edge(Edge(source_id="a:File", target_id="b.ts:g:Function", type=call, confidence=0.95, metadata={"source_specifier": "./b"}))
    return GraphIndex(g)


def _place(line: int, *targets: tuple[str, int, str], why: str = "", name: str = "x") -> dict:
    row: dict = {"file": "a.ts", "line": line, "col": 0, "name": name, "shape": "f()", "targets": [list(t) for t in targets]}
    return {**row, "why": why} if why else row


def test_every_place_gets_one_label(index: GraphIndex) -> None:
    assert label(_place(3, ("b.ts", 2, "m")), index)["label"] == "linked"
    assert "possible" not in label(_place(3, ("b.ts", 2, "m")), index)
    assert label(_place(4, ("b.ts", 5, "n")), index)["possible"] is True  # only a guess links it
    assert label(_place(5, why="outside"), index)["label"] == "outside"
    assert label(_place(5, why="parameter"), index)["label"] == "runtime"
    assert label(_place(5, why="unresolved"), index)["label"] == "unread"
    missing = label(_place(5, ("b.ts", 1, "C")), index)
    assert (missing["label"], missing["lacks"]) == ("MISSING", "no link")
    assert label(_place(5, ("b.ts", 10, "field")), index)["lacks"] == "the target is not a symbol"


def test_an_import_link_serves_top_level_code_only(index: GraphIndex) -> None:
    g = ("b.ts", 30, "g")
    assert label(_place(12, g), index)["label"] == "linked"  # the file's own code
    assert label(_place(5, g), index)["label"] == "MISSING"  # inside f: the file's import is not f's call


def test_links_are_judged_by_the_same_places(index: GraphIndex) -> None:
    rows = [label(p, index) for p in (_place(3, ("b.ts", 2, "m")), _place(12, why="outside"))]
    tally, wrong = judge_links(rows, index)
    assert tally == {"certain: right": 1, "possible: not the declared target": 1, "certain: wrong, an import that is no call": 1}
    assert [w["target"] for w in wrong] == ["b.ts:g:Function"]
    unread = [*rows, label(_place(13, why="unread", name="g"), index)]
    assert judge_links(unread, index)[0]["certain: not judged"] == 1  # the call may be in the code that was left out


@pytest.mark.parametrize("tier", ["constructor_init", "fixture"])
def test_a_link_where_no_call_is_written_is_not_judged(tier: str) -> None:
    graph = KnowledgeGraph()
    graph.add_node(_node("a.py:test_sale:Function", "test_sale", NodeKind.FUNCTION, "a.py", 1, 3))
    graph.add_node(_node("a.py:cart:Function", "cart", NodeKind.FUNCTION, "a.py", 5, 6))
    source, target = "a.py:test_sale:Function", "a.py:cart:Function"
    graph.add_edge(Edge(source_id=source, target_id=target, type=EdgeType.CALLS, confidence=1.0, metadata={"resolution_tier": tier}))
    index = GraphIndex(graph)
    assert judge_links([label({**_place(2, why="outside"), "file": "a.py"}, index)], index) == ({}, [])


def test_rust_places_reach_into_macro_arguments() -> None:
    source = b'fn f() { a::b(1); x.m::<u8>(); LOG.m(); g().m(); eq!(h(1), c.k(), v!["s"]); (self.cb)(1); }'
    root = Parser(Language(tree_sitter_rust.language())).parse(source).root_node
    found = {(name.text.decode() if name and name.text else "", shape, sure) for name, _, shape, sure in places(root)}
    assert found == {
        ("b", "path::f()", True),
        ("m", "x.m()", True),
        ("m", "mod.m()", True),
        ("m", "f().m()", True),
        ("g", "f()", True),
        ("eq", "macro!", True),
        ("h", "f() in a macro", False),
        ("k", "x.m() in a macro", False),
        ("v", "macro! in a macro", False),
        ("", "computed()", True),
    }


def test_a_rust_call_that_says_its_type_is_a_place_in_a_macro_too() -> None:
    source = b"fn f() { eq!(r.json::<Vec<Vec<u8>>>(), get::<i32, _>(5), A::<T>::new(1), x < y, z::<u8>); }"
    root = Parser(Language(tree_sitter_rust.language())).parse(source).root_node
    inside = {(name.text.decode() if name and name.text else "", shape) for name, _, shape, sure in places(root) if not sure}
    assert inside == {("json", "x.m() in a macro"), ("get", "f() in a macro"), ("new", "f() in a macro")}
