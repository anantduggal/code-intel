"""One method of one type, written in two files that a `cfg` chooses from: `mod unix;` beside `mod windows;`."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages import rust_calls
from pipeline.languages.rust import Crate, Item, Module, Resolver

pytest.importorskip("tree_sitter_rust")

# what stands behind `->` are the calls of the function: file:function
MAIN = """\
#![allow(dead_code, unused_variables, unexpected_cfgs)]
#[cfg(a)] mod x;
#[cfg(not(a))] mod y;
mod early;
mod late;
pub struct Handle;
pub struct Slot<T>(pub T);
pub enum State { Early, Late }
pub trait Core { fn core(&self); }
pub trait Takes<T> { fn takes(&self, value: T); }
#[cfg(a)] pub struct Twice { pub one: u8 }
#[cfg(not(a))] pub struct Twice { pub two: u8 }
fn both(h: &Handle) { h.open(); Handle::make(); h.core() }  // -> x:Handle.open y:Handle.open x:Handle.make y:Handle.make x:<Handle as crate.Core>.core y:<Handle as Core>.core
#[cfg(a)]
fn under_a(h: &Handle) { h.open() }  // -> x:Handle.open
#[cfg(not(a))]
fn not_under_a(h: &Handle) { h.open() }  // -> y:Handle.open
fn of_a_generic(s: &Slot<u8>) { s.get() }  // -> x:Slot.get y:Slot.get
fn made_early() { let s: State = early::Step.into(); }
fn main() {
    let h = Handle;
    both(&h);
    of_a_generic(&Slot(1));
    x_or_y();
}
#[cfg(a)]
fn x_or_y() { x::free(&Handle) }  // -> x:free
#[cfg(not(a))]
fn x_or_y() { y::free(&Handle) }  // -> y:free
"""
X = """\
use crate::Slot;
impl crate::Handle {
    pub(crate) fn open(&self) { self.inner() }  // -> x:Handle.inner
    pub(crate) fn make() {}
    fn inner(&self) {}
    fn inside(&self) { self.open(); self.core() }  // -> x:Handle.open x:<Handle as crate.Core>.core
}
impl crate::Core for crate::Handle {
    fn core(&self) {}
}
impl Slot<u8> {
    pub(crate) fn get(&self) {}
}
use crate::Core;
pub(crate) fn free(h: &crate::Handle) { h.open(); h.core() }  // -> x:Handle.open x:<Handle as crate.Core>.core
"""
Y = """\
use crate::{Core, Handle, Slot};
impl Handle {
    pub(crate) fn open(&self) { self.inner() }  // -> y:Handle.inner
    pub(crate) fn make() {}
    fn inner(&self) {}
    fn inside(&self) { self.open(); self.core() }  // -> y:Handle.open y:<Handle as Core>.core
}
impl Core for Handle {
    fn core(&self) {}
}
impl Slot<u8> {
    pub(crate) fn get(&self) {}
}
pub(crate) fn free(h: &Handle) { h.open(); h.core() }  // -> y:Handle.open y:<Handle as Core>.core
"""
# in every build, one beside the other: the same text, but a type of its own in each file
STEP = """\
use crate::{{Handle, Slot, State, Takes}};
pub struct Step;
impl From<Step> for State {{
    fn from(_step: Step) -> State {{ State::{0} }}
}}
impl Takes<Step> for Handle {{
    fn takes(&self, _value: Step) {{}}
}}
impl Slot<Step> {{
    pub fn kept(&self) {{}}
}}
pub fn keep(s: &Slot<Step>) {{ s.kept() }}
"""
FILES = {
    "Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/main.rs": MAIN,
    "src/x.rs": X,
    "src/y.rs": Y,
    "src/early.rs": STEP.format("Early"),
    "src/late.rs": STEP.format("Late"),
}


def _short(node_id: str) -> str:
    path, name, _kind = node_id.rsplit(":", 2)
    return f"{Path(path).stem}:{name.partition('#')[0]}"


@pytest.fixture(scope="module")
def graph(tmp_path_factory: pytest.TempPathFactory):
    return build_graph(tmp_path_factory.mktemp("two_files"), FILES)


def test_a_call_leads_to_the_method_in_each_file(graph) -> None:
    """The first file's had all the calls, those from inside the second file, too."""
    calls: dict[str, set[str]] = {}
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        calls.setdefault(_short(e.source_id), set()).add(_short(e.target_id))
    want: dict[str, set[str]] = {}
    for path, text in FILES.items():
        owner = ""
        for line in text.splitlines():
            owner = m[1] + "." if (m := re.match(r"impl (?:crate::)?(\w+)", line)) else "" if line.startswith("}") else owner
            if m := re.match(r"\s*(?:pub(?:\(crate\))? )?fn (\w+).*// -> (.*)", line):
                want.setdefault(f"{Path(path).stem}:{owner}{m[1]}", set()).update(re.findall(r"\w+:(?:<.*?>)?[\w.]+", m[2]))
    assert {name: calls.get(name, set()) for name in want} == want


def test_neither_file_is_told_dead(graph) -> None:
    said = {_short(n.id): (n.metadata or {}).get("dead_status") for n in graph.iter_nodes() if n.id.startswith(("src/x.rs", "src/y.rs"))}
    for file in "xy":
        assert [said[f"{file}:Handle.{name}"] for name in ("open", "make", "inner")] == ["alive"] * 3
        assert said[f"{file}:Handle.inside"] == "dead"


def test_two_impls_that_one_build_has_stay_two(graph) -> None:
    """`From<Step>` in two files, each with a `Step` of its own: no cfg, so rustc takes them as two."""
    kept = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if ".kept" in e.target_id]
    assert not [e for e in kept if e.source_id.split(":")[0] != e.target_id.split(":")[0] and (e.metadata or {}).get("cfg_twin")]
    assert not [e.id for e in graph.get_edges(edge_type=EdgeType.CALLS) if ".takes" in e.target_id or ".from" in e.target_id]


def test_a_type_that_stands_twice_is_used_twice(tmp_path: Path) -> None:
    main = MAIN.replace("fn main() {\n", "fn of_twice(t: Twice) { let Twice { .. } = t; }\nfn main() {\n")
    g = build_graph(tmp_path, {**FILES, "src/main.rs": main})
    used = {e.target_id for e in g.get_edges(edge_type=EdgeType.USES_TYPE) if ":of_twice:" in e.source_id}
    assert used == {"src/main.rs:Twice:Class", "src/main.rs:Twice#2:Class"}


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
@pytest.mark.parametrize("cfgs", [(), ("a",)])
def test_rustc_takes_the_program_under_each_cfg(tmp_path: Path, cfgs: tuple[str, ...]) -> None:
    (tmp_path / "src").mkdir()
    for name, text in FILES.items():
        (tmp_path / name).write_text(text)
    command = ["rustc", "--edition", "2021", "--emit=metadata", "--out-dir", str(tmp_path), *(x for c in cfgs for x in ("--cfg", c))]
    done = subprocess.run([*command, str(tmp_path / "src/main.rs")], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def test_many_impls_of_one_trait_are_not_compared_with_each_other() -> None:
    """The error type of a large SDK has an `impl From<X>` for each operation: 2,000 of them took 9 s more to build than none."""
    count, module = 2000, Module(Crate("t", "t", "lib", "src/lib.rs", ""), (), "src/lib.rs")
    owner = Item("Error", "struct", "src/lib.rs:Error:Class", module)
    asked: list[object] = []

    class Graph(KnowledgeGraph):
        def get_node(self, node_id: str) -> Node | None:
            asked.append(node_id)
            return super().get_node(node_id)

    class Asked(Resolver):
        def one_or_the_other(self, one: tuple, other: tuple) -> bool:
            asked.append((one, other))
            return False

    graph, st = Graph(), rust_calls._RepoState()
    for i in range(count):
        trait = "From<Step>" if i % 2 else f"From<T{i}>"  # the same words, each with a `Step` of its own module, or other ones
        node_id = f"src/m{i}.rs:<Error as {trait}>.from:Method"
        st.items[node_id] = Item("from", "method", node_id, module, trait="From", owner_item=owner, self_text="Error")
        graph.add_node(Node(node_id, "from", NodeKind.METHOD, f"src/m{i}.rs", 1, 1, metadata={"trait": trait}))
    asked.clear()
    assert rust_calls._twins(st, graph, Asked(st)) == ({}, {})
    assert len(asked) <= 2 * count
