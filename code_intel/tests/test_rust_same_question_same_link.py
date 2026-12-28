"""Two functions that are the same have the same links, whichever file is read first."""

from __future__ import annotations

from pathlib import Path
from typing import Never

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.rust import Resolver
from pipeline.what_was_read import Answers, Reads

pytest.importorskip("tree_sitter_rust")

LIB = """\
pub mod one;
pub mod two;
pub mod a;
pub mod b;
#[cfg(feature = "rt")]
pub use one::Join;
#[cfg(not(feature = "rt"))]
pub use two::Join;
pub trait Get { fn get(&self); }
pub struct Bag<T>(T);
impl<T> Bag<T> { pub fn make() -> Bag<T> { todo!() } }
impl Get for Bag<Join> { fn get(&self) {} }
impl Get for Bag<u8> { fn get(&self) {} }
"""


def test_a_type_with_two_meanings_in_the_head_of_an_impl(tmp_path: Path) -> None:
    """`impl Get for Bag<Join>`: what `Join` is, a `cfg` says. That was told to the first file alone that asked."""
    user = "use crate::{Bag, Get};\npub fn go() { let b = Bag::make(); b.get(); }\n"
    files = {"src/one.rs": "pub struct Join;\n", "src/two.rs": "pub struct Join;\n", "src/a.rs": user, "src/b.rs": user}
    toml = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n[features]\nrt = []\n'
    graph = build_graph(tmp_path / "graph", {"Cargo.toml": toml, "src/lib.rs": LIB, **files})

    def links(path: str) -> list:
        return [(e.target_id, e.confidence, e.metadata) for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id.startswith(path)]

    assert len(links("src/a.rs")) == 3
    assert links("src/a.rs") == links("src/b.rs")
    assert [bool((said or {}).get("cfg_twin")) for target, _sure, said in links("src/b.rs") if ".get" in target] == [True, True]


def test_an_answer_is_kept_for_the_name_that_was_chosen() -> None:
    """In `impl Eat<Self> for Join` and `impl Bite<Self> for Join` two names have one `Join` as their second meaning."""
    res, reads = Resolver.__new__(Resolver), Reads()
    answers: Answers[tuple, tuple[str, dict[tuple[int, str], set[int]]]] = Answers(reads)
    for name in ("Eat", "Bite"):
        res.choice = {(1, name): 500}
        res.met = {}

        def ask(name: str = name) -> str:
            res.met[(1, name)] = {501}
            reads.now.add(("t", "Join"))
            return name

        def note_choices(name: str = name) -> None:
            reads.now.add(("choice", name))

        assert res.kept(answers, (), ask, note_choices) == name
        reads.now.clear()
        res.met = {}

        def unexpected() -> Never:
            pytest.fail("the lookup should have been kept for this choice")

        assert res.kept(answers, (), unexpected, unexpected) == name
        assert reads.now == {("t", "Join"), ("choice", name)}
        assert res.met == {(1, name): {501}}
        reads.now.clear()


def test_what_a_head_means_under_one_cfg_is_not_kept_for_the_next(tmp_path: Path) -> None:
    """Of `impl Bag<Join>` and `impl Bag<u8>` a `Bag<Join>` has the first, whatever `Join` is. The head was kept as it is under one `cfg`, and compared
    with what the call means under the other."""
    lib = """\
pub mod one;
pub mod two;
pub mod a;
pub mod b;
#[cfg(feature = "rt")]
pub use one::Join;
#[cfg(not(feature = "rt"))]
pub use two::Join;
pub struct Bag<T>(pub T);
impl Bag<Join> { pub fn get(&self) {} }
impl Bag<u8> { pub fn get(&self) {} }
"""
    user = "use crate::{Bag, Join};\npub fn go(b: &Bag<Join>) { b.get(); }\n"
    files = {"src/one.rs": "pub struct Join;\n", "src/two.rs": "pub struct Join;\n", "src/a.rs": user, "src/b.rs": user}
    toml = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n[features]\nrt = []\n'
    graph = build_graph(tmp_path / "graph", {"Cargo.toml": toml, "src/lib.rs": lib, **files})
    of = {
        path: [graph.get_node(e.target_id) for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id.startswith(path)]
        for path in ("src/a.rs", "src/b.rs")
    }
    line = lib.split("\n").index("impl Bag<Join> { pub fn get(&self) {} }") + 1
    assert {path: [node.start_line for node in to if node is not None] for path, to in of.items()} == {
        "src/a.rs": [line],
        "src/b.rs": [line],
    }


def _go(tmp_path: Path, lib: str) -> dict[str, list[tuple[str, float]]]:
    toml = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n[features]\nrt = []\n'
    graph = build_graph(tmp_path / "graph", {"Cargo.toml": toml, "src/lib.rs": lib})
    links: dict[str, list[tuple[str, float]]] = {}
    for e in sorted(graph.get_edges(edge_type=EdgeType.CALLS), key=lambda e: e.target_id):
        links.setdefault(e.source_id.split(":")[1], []).append((e.target_id.split(":")[1], e.confidence))
    return links


CALLERS = """\
#[cfg(feature = "rt")]
pub fn with(j: &m::Join) { j.go(); }
#[cfg(not(feature = "rt"))]
pub fn without(j: &m::Join) { j.go(); }
pub fn any(j: &m::Join) { j.go(); }
pub fn other(j: &a::Join) { j.go(); }
"""


def test_a_struct_beside_an_alias_and_a_use_of_its_name(tmp_path: Path) -> None:
    """tokio's `JoinHandle`: the struct was not seen behind the alias, and what is written for it was taken for a method of the type that the `use` brings in."""
    lib = """\
pub mod a { pub struct Join; impl Join { pub fn go(&self) {} } }
pub mod b { pub struct Other; impl Other { pub fn go(&self) {} } }
pub mod m {
    #[cfg(all(feature = "rt", unix))]
    pub use crate::a::Join;
    #[cfg(all(feature = "rt", not(unix)))]
    pub type Join = crate::b::Other;
    #[cfg(not(feature = "rt"))]
    pub struct Join;
    #[cfg(not(feature = "rt"))]
    impl Join { pub fn go(&self) {} }
}
"""
    assert _go(tmp_path, lib + CALLERS) == {
        "with": [("a.Join.go", 0.8), ("b.Other.go", 0.8)],
        "without": [("m.Join.go", 0.8)],
        "any": [("a.Join.go", 0.8), ("b.Other.go", 0.8), ("m.Join.go", 0.8)],
        "other": [("a.Join.go", 0.8)],
    }


def test_an_alias_that_is_another_type_under_another_cfg(tmp_path: Path) -> None:
    """tokio's `AtomicUnsignedShort`: the second type was never seen, and its methods looked dead."""
    lib = """\
pub mod a { pub struct Join; impl Join { pub fn go(&self) {} } }
pub mod b { pub struct Other; impl Other { pub fn go(&self) {} } }
pub mod m {
    #[cfg(feature = "rt")]
    pub type Join = crate::a::Join;
    #[cfg(not(feature = "rt"))]
    pub type Join = crate::b::Other;
}
"""
    assert _go(tmp_path, lib + CALLERS) == {
        "with": [("a.Join.go", 0.8)],
        "without": [("b.Other.go", 0.8)],
        "any": [("a.Join.go", 0.8), ("b.Other.go", 0.8)],
        "other": [("a.Join.go", 0.8)],
    }


def test_the_other_calls_of_a_line_have_no_mark(tmp_path: Path) -> None:
    """tokio's `handle.inner.driver().io.as_ref()`: `driver()` is one method in every build, and what stands behind it is not."""
    lib = """\
pub struct Far; impl Far { pub fn go(&self) {} }
#[cfg(feature = "rt")]
pub type Join = Far;
#[cfg(not(feature = "rt"))]
pub struct Join;
#[cfg(not(feature = "rt"))]
impl Join { pub fn go(&self) {} }
pub struct Hold; impl Hold { pub fn join(&self) -> Join { todo!() } }
macro_rules! keep { ($e:expr) => { let _ = $e; }; }
pub fn one() {}
pub fn two() {}
pub fn any(h: &Hold) { h.join().go(); keep!(one()); keep!(two()); }
"""
    toml = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n[features]\nrt = []\n'
    graph = build_graph(tmp_path / "graph", {"Cargo.toml": toml, "src/lib.rs": lib})
    marks = {e.target_id.split(":")[1]: (e.metadata or {}).get("cfg_twin", False) for e in graph.get_edges(edge_type=EdgeType.CALLS)}
    assert {to: is_marked for to, is_marked in marks.items() if to != "keep!"} == {
        "Far.go": True,
        "Join.go": True,
        "Hold.join": False,
        "one": False,
        "two": False,
    }


def test_two_structs_beside_a_use_of_their_name(tmp_path: Path) -> None:
    """Structs alone are twins and one stands for all. Beside a `use` the name has several meanings, and each struct is one of them."""
    lib = """\
pub mod a { pub struct Join; impl Join { pub fn go(&self) {} } }
pub mod b { pub struct Other; impl Other { pub fn go(&self) {} } }
pub mod far { pub struct Hold; impl Hold { pub fn get(&self) -> crate::a::Join { todo!() } } }
pub mod m {
    #[cfg(feature = "rt")]
    pub use crate::far::Hold;
    #[cfg(all(not(feature = "rt"), unix))]
    pub struct Hold;
    #[cfg(all(not(feature = "rt"), unix))]
    impl Hold { pub fn get(&self) -> crate::a::Join { todo!() } }
    #[cfg(all(not(feature = "rt"), not(unix)))]
    pub struct Hold;
    #[cfg(all(not(feature = "rt"), not(unix)))]
    impl Hold { pub fn get(&self) -> crate::b::Other { todo!() } }
}
pub fn any(h: &m::Hold) { h.get().go(); }
"""
    links = _go(tmp_path, lib)
    assert {target for target, _sure in links["any"]} == {"far.Hold.get", "m.Hold.get", "m.Hold.get#2", "a.Join.go", "b.Other.go"}
