"""A method of a project's trait on a value of another crate, whose type nobody here can say: `Request::new(()).into_parts().0.extract()`."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

# Behind each function: what it may call. `outside` is another crate, so what its functions give has no type.
LIB = """\
pub mod ext {
    pub struct Row; impl Row { pub fn id(&self) -> u8 { 1 } }
    pub trait PartsExt { fn extract(&mut self) -> Row; fn sized(&self, n: u8) -> u8; fn len(&self) -> usize; }
    impl PartsExt for outside::Parts {
        fn extract(&mut self) -> Row { Row }
        fn sized(&self, n: u8) -> u8 { n }
        fn len(&self) -> usize { 0 }
    }
    pub trait IterExt: Iterator { fn collected(self) -> Vec<u8> where Self: Sized { vec![] } }
    impl<T: Iterator> IterExt for T {}
    pub trait Own { fn only_own(&self) -> u8; }
    impl Own for Row { fn only_own(&self) -> u8 { 1 } }
    pub trait First { fn twice(&self) -> u8; }
    impl First for outside::Parts { fn twice(&self) -> u8 { 1 } }
    pub trait Second { fn twice(&self) -> u8; }
    impl Second for outside::Parts { fn twice(&self) -> u8 { 2 } }
    pub trait Shared { fn layer(&self) -> u8; }
    impl Shared for outside::Parts { fn layer(&self) -> u8 { 1 } }
    pub struct Route; impl Route { pub fn layer(&self) -> u8 { 2 } }
}
pub mod by_name { use super::ext::PartsExt; pub fn named() { let mut p = outside::parts(); p.extract(); } }  // PartsExt.extract
pub mod by_glob { use super::ext::*; pub fn globbed() { let mut p = outside::parts(); p.extract(); } }  // PartsExt.extract
pub mod by_underscore { use super::ext::PartsExt as _; pub fn hidden() { let mut p = outside::parts(); p.extract(); } }  // PartsExt.extract
pub mod in_function { pub fn inside() { use super::ext::PartsExt; let mut p = outside::parts(); p.extract(); } }  // PartsExt.extract
pub mod chained { use super::ext::*; pub fn result() { let mut p = outside::parts(); p.extract().id(); } }  // PartsExt.extract Row.id
pub mod blanket { use super::ext::IterExt; pub fn on_any() { outside::rows().collected(); } }  // IterExt.collected
pub mod std_name { use super::ext::PartsExt; pub fn length() { outside::parts().len(); } }  // PartsExt.len
pub mod not_in_scope { pub fn without() { let mut p = outside::parts(); p.extract(); } }  //
pub mod other_count { use super::ext::PartsExt; pub fn too_many() { outside::parts().sized(1, 2); } }  //
pub mod on_own_types { use super::ext::Own; pub fn own() { outside::parts().only_own(); } }  //
pub mod two_in_scope { use super::ext::{First, Second}; pub fn either() { outside::parts().twice(); } }  //
pub mod one_of_two { use super::ext::First; pub fn first() { outside::parts().twice(); } }  // First.twice
pub mod also_a_method { use super::ext::Shared; pub fn shared() { outside::parts().layer(); } }  //
pub mod known { use super::ext::{Own, Row}; pub fn typed(r: Row) { r.only_own(); } }  // <Row as Own>.only_own!
"""


def test_the_one_trait_in_scope_with_that_method_may_be_meant(tmp_path: Path) -> None:
    manifest = '[package]\nname = "scope"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\noutside = "1"\n'
    graph = build_graph(tmp_path, {"Cargo.toml": manifest, "src/lib.rs": LIB})
    expected = {m[1]: set(re.findall(r"<\w+ as \w+>\S+|\S+", m[2])) for m in re.finditer(r"pub fn (\w+)\([^\n]*//(.*)$", LIB, re.M)}
    found: dict[str, set[str]] = {name: set() for name in expected}
    for edge in graph.iter_edges():
        source, target = edge.source_id.split(":")[1].rsplit(".", 1)[-1], edge.target_id.split(":")[1]
        if edge.type == EdgeType.CALLS and source in found:
            found[source].add(re.sub(r"^ext\.", "", target).replace("ext.", "") + ("" if edge.confidence == 0.6 else "!"))
    assert found == expected
