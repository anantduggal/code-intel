"""A `use` and a function that stand in a block of a function count there, whatever holds the block (Rust Reference, scopes of names: item scopes).

rustc is the judge of the programs (Rust 1.100): each builds, and `f` calls `far::go` and not the `go` beside it."""

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph, call_pairs, dead_status

pytest.importorskip("tree_sitter_rust")

HEAD = """mod far { pub fn go() -> usize { 1 } }
pub fn go() -> usize { 9 }
pub fn run<F: Fn() -> usize>(f: F) -> usize { f() }
pub struct Pair { pub a: usize }
pub struct Of<const K: usize>;
"""
IN_A_BLOCK = {
    "a closure that is handed on": "run(|| { use crate::far::go; go() })",
    "one in a closure that is handed on": "run(|| run(|| { use crate::far::go; go() }))",
    "a closure in a chain": "Some(1).map(|x: usize| { use crate::far::go; x + go() }).unwrap_or(0)",
    "an argument": "usize::max({ use crate::far::go; go() }, 1)",
    "a field": "Pair { a: { use crate::far::go; go() } }.a",
    "the guard of an arm": "match 1 { 1 if { use crate::far::go; go() } > 1 => 1, _ => 0 }",
    "an `if let` with a second condition": "if let Some(x) = Some(1) { x } else if { use crate::far::go; go() } > 1 { 1 } else { 0 }",
    "a block itself": "{ use crate::far::go; go() }",
}


@pytest.mark.parametrize("body", IN_A_BLOCK.values(), ids=IN_A_BLOCK)
def test_a_use_holds_in_its_block(tmp_path: Path, body: str) -> None:
    graph = _built(tmp_path, f"{HEAD}pub fn f() -> usize {{ {body} }}\n")
    assert [callee for caller, callee in _calls(graph) if caller == "f" and callee.endswith("go")] == ["far.go"]
    assert dead_status(graph, "src/lib.rs:far.go:Function") == "alive"


def test_a_function_of_a_closure_is_called_there(tmp_path: Path) -> None:
    graph = _built(
        tmp_path,
        "pub fn run<F: Fn() -> usize>(f: F) -> usize { f() }\nfn one() -> usize { 1 }\n"
        "pub fn f() -> usize { run(|| { fn deep() -> usize { one() } deep() }) }\n",
    )
    assert {("f", "f.deep"), ("f.deep", "one")} <= _calls(graph)
    assert ("f", "one") not in _calls(graph)


def test_a_use_holds_in_no_other_block(tmp_path: Path) -> None:
    graph = _built(
        tmp_path,
        f"{HEAD}pub fn f() -> usize {{ run(|| {{ use crate::far::go; go() }}) }}\npub fn g() -> usize {{ run(|| {{ use crate::far::go as _; go() }}) }}\n"
        "pub fn h() -> usize { run(|| { use crate::far::go; go() }) + go() }\n",
    )
    assert {pair for pair in _calls(graph) if pair[1].endswith("go")} == {("f", "far.go"), ("g", "go"), ("h", "far.go"), ("h", "go")}


RUN = "pub fn run<F: Fn() -> u8>(f: F) -> u8 { f() }\n"
IN_USE = {
    "a function of a closure beside one of the module": "fn step() -> u8 { 1 }\npub fn f() -> u8 {\n    let a = run(|| { fn step() -> u8 { 2 } step() });\n    a + step()\n}\n",
    "a function of a block beside one of the module": "fn step() -> u8 { 1 }\npub fn f() -> u8 {\n    let a = { fn step() -> u8 { 2 } step() };\n    a + step()\n}\n",
    "a type of one name in each closure": "pub fn f() -> u8 {\n    run(|| { struct S { x: u8 } impl S { fn go(&self) -> u8 { self.x } } S { x: 1 }.go() })\n"
    "        + run(|| { struct S { y: u8 } impl S { fn go(&self) -> u8 { self.y } } S { y: 1 }.go() })\n}\n",
    "a type of one name in each block": "pub fn f() -> u8 {\n    let a = { struct S(u8); impl S { fn go(&self) -> u8 { self.0 } } S(1).go() };\n"
    "    let b = { struct S(u8); impl S { fn go(&self) -> u8 { self.0 } } let s = S(1); s.go() };\n    a + b\n}\n",
    "a function of the block around": "pub fn f() -> u8 {\n    let a = { fn one() -> u8 { 1 } run(|| { fn two() -> u8 { one() } two() }) };\n    fn three() -> u8 { 3 }\n    a + three()\n}\n",
    "a use of a block further inside": "mod far { pub fn step() -> u8 { 1 } }\npub fn f() -> u8 {\n    fn step() -> u8 { 2 }\n    step() + run(|| { use crate::far::step; step() })\n}\n",
}


@pytest.mark.parametrize("code", IN_USE.values(), ids=IN_USE)
def test_an_item_holds_in_its_block(tmp_path: Path, code: str) -> None:
    graph = _built(tmp_path, RUN + code)
    status = {
        node.id.split(":", 1)[1]: dead_status(graph, node.id)
        for node in graph.iter_nodes()
        if node.kind in (NodeKind.FUNCTION, NodeKind.METHOD)
    }
    assert len(status) > 2 and {name: word for name, word in status.items() if word != "alive"} == {}


def test_a_method_of_a_type_in_each_block_has_its_own_calls(tmp_path: Path) -> None:
    graph = _built(
        tmp_path,
        "pub fn f() -> u8 {\n    let a = { struct S { x: u8 }\n        impl S { fn go(&self) -> u8 { self.x } }\n        S { x: 1 }.go()\n    };\n"
        "    let b = { struct S { y: u8 }\n        impl S { fn go(&self) -> u8 { self.y } }\n        S { y: 1 }.go()\n    };\n    a + b\n}\n",
    )
    at = {node.id: node.start_line for node in graph.iter_nodes()}
    assert {(edge.metadata["call_line"], at[edge.target_id]) for edge in graph.get_edges(edge_type=EdgeType.CALLS)} == {(4, 3), (8, 7)}


def test_a_macro_that_a_function_exports_is_reached_by_its_path(tmp_path: Path) -> None:
    graph = _built(
        tmp_path,
        "pub fn f() -> u8 {\n    #[macro_export]\n    macro_rules! out { () => { 1 }; }\n    out!()\n}\npub mod m { pub fn g() -> u8 { crate::out!() } }\n",
    )
    assert _calls(graph) == {("f", "f.out!"), ("m.g", "f.out!")}


def test_a_macro_holds_from_its_end_to_that_of_its_block(tmp_path: Path) -> None:
    graph = _built(
        tmp_path,
        "macro_rules! m { () => { 1 }; }\npub fn f() -> u8 {\n    let a = m!();\n    macro_rules! m { () => { 2 }; }\n    let b = { macro_rules! m { () => { 3 }; }\n        m!()\n    };\n"
        "    a + b + m!()\n}\npub fn g() -> u8 { m!() }\n",
    )
    at = {node.id: node.start_line for node in graph.iter_nodes()}
    calls = {
        (edge.source_id.split(":")[1], edge.metadata["call_line"], at[edge.target_id]) for edge in graph.get_edges(edge_type=EdgeType.CALLS)
    }
    assert calls == {("f", 3, 1), ("f", 6, 5), ("f", 8, 4), ("g", 10, 1)}


def test_a_macro_of_a_function_is_seen_there_alone(tmp_path: Path) -> None:
    graph = _built(
        tmp_path,
        "pub fn run<F: Fn() -> usize>(f: F) -> usize { f() }\nfn one() -> usize { 1 }\nfn two() -> usize { 2 }\n"
        "pub fn f() -> usize { run(|| { macro_rules! take { () => { one() }; } take!() }) }\n"
        "pub fn g() -> usize { macro_rules! take { () => { two() }; } fn deep() -> usize { take!() } deep() + run(|| take!()) }\n"
        "pub mod m { macro_rules! take { () => { 3 }; } pub fn h() -> usize { take!() } }\n",
    )
    assert {pair for pair in _calls(graph) if pair[1].endswith("!")} == {
        ("f", "f.take!"),
        ("g", "g.take!"),
        ("g.deep", "g.take!"),
        ("m.h", "m.take!"),
    }
    assert {dead_status(graph, f"src/lib.rs:{name}:Function") for name in ("one", "two")} == {"alive"}


def _calls(graph: KnowledgeGraph) -> set[tuple[str, str]]:
    return {(caller.split(":")[1], callee.split(":")[1]) for caller, callee in call_pairs(graph)}


def _built(tmp_path: Path, code: str) -> KnowledgeGraph:
    return build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": code})
