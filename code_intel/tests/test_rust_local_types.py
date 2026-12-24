"""A type written in a function belongs to that function: `fn one() { struct Wr; impl Wr { .. } }` beside another function with its own `Wr`."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

# Behind each function: what it calls; behind a type: the traits it implements.
SOURCE = """\
#![allow(dead_code, non_local_definitions)]
use std::{future::Future, ops::Deref, pin::Pin, task::{Context, Poll}};
pub trait Job { fn run(&self) -> u8; }
pub struct Wide; impl Wide { pub fn show(&self) -> u8 { 0 } }
pub struct Out; impl Out { pub fn show(&self) -> u8 { 1 } }
pub struct Other; impl Other { pub fn show(&self) -> u8 { 2 } }
pub fn one() -> u8 { struct Wr; impl Wr { fn show(&self) -> u8 { 1 } } Wr.show() }  // one.Wr.show
pub fn two() -> u8 { struct Wr; impl Wr { fn show(&self) -> u8 { 2 } fn only(&self) -> u8 { 2 } } let w = Wr; w.show() + w.only() }  // two.Wr.show two.Wr.only
pub fn three() -> u8 { struct Wr; impl Job for Wr { fn run(&self) -> u8 { 3 } } let w: Wr = Wr; w.run() }  // three.<Wr as Job>.run
pub fn namesake() -> u8 { struct Wide; impl Wide { fn show(&self) -> u8 { 4 } } let w: Wide = Wide; w.show() }  // namesake.Wide.show
pub fn of_the_module() -> u8 { impl Wide { fn more(&self) -> u8 { 5 } } Wide.more() + Wide.show() }  // of_the_module.Wide.more Wide.show
pub fn around() -> u8 {  // around.inner
    struct Wr; impl Wr { fn show(&self) -> u8 { 6 } fn made() -> Wr { Wr } fn again(&self) -> u8 { 6 } }
    fn inner() -> u8 { Wr::made().again() + Wr.show() }  // around.Wr.made around.Wr.again around.Wr.show
    inner()
}
pub fn own_made() -> u8 { struct Wr; impl Wr { fn made() -> Wr { Wr } fn again(&self) -> u8 { 7 } } Wr::made().again() }  // own_made.Wr.made own_made.Wr.again
pub fn solo() -> u8 {  // solo.inner
    struct Pt; impl Pt { fn show(&self) -> u8 { 1 } fn again(&self) -> u8 { let w = Pt; w.show() } fn make() -> Pt { Pt } }
    fn inner() -> u8 { Pt::make().again() }  // solo.Pt.make solo.Pt.again
    inner()
}
pub fn makes_another() -> u8 { struct Pt; impl Pt { fn make() -> Out { Out } } Pt::make().show() }  // makes_another.Pt.make Out.show
pub mod jobs { pub trait Work { fn work(&self) -> u8; } pub struct Pay; impl Pay { pub fn show(&self) -> u8 { 3 } } struct Out; }
pub fn by_a_use() -> u8 { use jobs::*; struct Wr; impl Wr { fn pay(&self) -> Pay { Pay } fn out(&self) -> Out { Out } } Wr.pay().show() + Wr.out().show() }  // by_a_use.Wr.pay jobs.Pay.show by_a_use.Wr.out Out.show
pub fn a_trait_by_a_use() -> u8 { use jobs::Work; struct Wr; impl Work for Wr { fn work(&self) -> u8 { 5 } } Wr.work() }  // a_trait_by_a_use.<Wr as Work>.work
pub fn a_shared_name() -> u8 { impl Other { fn wide(&self) -> u8 { 5 } } Other.wide() }  // a_shared_name.Other.wide
pub fn a_shared_name_of_its_own() -> u8 { struct Other; impl Other { fn wide(&self) -> u8 { 6 } } Other.wide() }  // a_shared_name_of_its_own.Other.wide
pub fn own_trait() -> u8 { trait Job { fn run(&self) -> u8; } struct Wr; impl Job for Wr { fn run(&self) -> u8 { 8 } } Wr.run() }  // own_trait.<Wr as Job>.run
pub fn a_field() -> u8 { struct In; impl In { fn show(&self) -> u8 { 9 } } struct Wr { i: In } Wr { i: In }.i.show() }  // a_field.In.show
pub fn another_field() -> u8 { struct In; impl In { fn show(&self) -> u8 { 9 } } struct Wr { i: In } Wr { i: In }.i.show() }  // another_field.In.show
pub fn points() -> u8 { struct Wr; impl Deref for Wr { type Target = Out; fn deref(&self) -> &Out { &Out } } Wr.show() }  // Out.show
pub fn points_elsewhere() -> u8 { struct Wr; impl Deref for Wr { type Target = Other; fn deref(&self) -> &Other { &Other } } Wr.show() }  // Other.show
pub async fn waits() -> u8 {  // Out.show
    struct Wait; impl Future for Wait { type Output = Out; fn poll(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<Out> { Poll::Ready(Out) } }
    Wait.await.show()
}
pub async fn waits_for_another() -> u8 {  // Other.show
    struct Wait; impl Future for Wait { type Output = Other; fn poll(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<Other> { Poll::Ready(Other) } }
    Wait.await.show()
}
impl Out { pub fn in_a_method(&self) -> u8 { struct Wr; impl Wr { fn show(&self) -> u8 { 10 } } Wr.show() } }  // Out.in_a_method.Wr.show
"""


def test_a_type_of_a_function_has_its_own_methods(tmp_path: Path) -> None:
    rustc = shutil.which("rustc")
    if rustc:
        (tmp_path / "judge.rs").write_text(SOURCE)
        run = [rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "judge.rs")]
        subprocess.run(run, check=True, capture_output=True, timeout=60)
    manifest = '[package]\nname = "types"\nversion = "0.1.0"\nedition = "2021"\n'
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": manifest, "src/lib.rs": SOURCE})
    expected, around = {}, ""
    for m in re.finditer(r"^( *)(?:impl Out \{ )?(?:pub )?(?:async )?fn (\w+)\([^\n]*// (.+)$", SOURCE, re.M):
        name = f"{around}.inner" if m[2] == "inner" else "Out.in_a_method" if m[2] == "in_a_method" else m[2]
        around = around if m[2] == "inner" else m[2]
        expected[name] = set(re.findall(r"(?:[\w.]*<[^>]*>)?[\w.]+", m[3]))
    found: dict[str, set[str]] = {name: set() for name in expected}
    traits = set()
    for edge in graph.iter_edges():
        source, target = edge.source_id.split(":")[1], edge.target_id.split(":")[1]
        if edge.type == EdgeType.CALLS and source in found:
            found[source].add(target)
        if edge.type == EdgeType.IMPLEMENTS and edge.source_id.endswith(":Class"):
            traits.add((source, target))
    assert found == expected
    assert traits == {("three.Wr", "Job"), ("own_trait.Wr", "own_trait.Job"), ("a_trait_by_a_use.Wr", "jobs.Work")}


def test_a_type_of_a_function_is_no_other_place_s_type(tmp_path: Path) -> None:
    """`mod op` stands in a macro call, so nobody knows the path to its `Op`: then a function's own `Op` changes nothing for it. And no `T`
    of a function is the `T` of `impl<T> .. for T`."""
    files = {
        "Cargo.toml": '[package]\nname = "types"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "some! { mod op; }\nmod rename;\npub trait Kill { fn kill(&self); }\nimpl<T: Copy> Kill for T { fn kill(&self) {} }\n",
        "src/op.rs": "pub struct Op<T>(T);\n",
        "src/rename.rs": "use crate::op::Op;\npub struct Rename;\nimpl Op<Rename> { pub fn rename() {} }\npub fn user() { Op::rename() }\n"
        "pub fn other() { enum Op { A } struct T; let _ = (Op::A, T); }\n",
    }
    edges = [(e.type, e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in build_graph(tmp_path, files).iter_edges()]
    assert [e for e in edges if e[0] == EdgeType.CALLS and e[1] == "user"] == [(EdgeType.CALLS, "user", "Op.rename")]
    assert not [e for e in edges if e[0] == EdgeType.IMPLEMENTS and e[1] == "other.T"]
