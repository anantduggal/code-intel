"""A type that a glob inside a function brings in: `fn total() { use model::*; let p: Pt = load(); p.show() }`."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

# Behind each function: what it calls. `model`, `other` and the crate itself have a Pt each.
SOURCE = """\
#![allow(dead_code, unused_imports)]
pub struct Pt; impl Pt { pub fn show(&self) -> u8 { 0 } pub fn made() -> Pt { Pt } }
pub struct Own; impl Own { pub fn own(&self) -> u8 { 0 } }
pub fn any<T>() -> T { todo!() }
pub mod model { pub struct Pt { pub x: u8 } impl Pt { pub fn show(&self) -> u8 { self.x } } pub enum Kind { Named, Pt } }
pub mod other { pub struct Pt { pub x: u8 } impl Pt { pub fn show(&self) -> u8 { 2 } } }
pub mod front { pub use super::model::*; }
pub mod shut { struct Pt; impl Pt { pub fn show(&self) -> u8 { 3 } } pub struct Open; mod deep { pub struct In; impl In { pub fn show(&self) -> u8 { 5 } } } }
pub mod deep { pub struct In; impl In { pub fn show(&self) -> u8 { 6 } } }
pub mod far { pub mod deep { pub struct In; impl In { pub fn show(&self) -> u8 { 7 } } } pub struct Off; impl Off { pub fn show(&self) -> u8 { 8 } } }
pub mod near { pub(crate) struct Pt; impl Pt { pub fn show(&self) -> u8 { 9 } } pub(crate) mod deep { pub struct In; impl In { pub fn show(&self) -> u8 { 1 } } } }
pub fn typed() -> u8 { use model::*; let p: Pt = any(); p.show() }  // any model.Pt.show
pub fn optional() -> u8 { use model::*; let mut p: Option<Pt> = None; p = Some(any()); p.unwrap().show() }  // any model.Pt.show
pub fn literal() -> u8 { use crate::model::*; let p = Pt { x: 1 }; p.show() }  // model.Pt.show
pub fn closure() -> u8 { use model::*; let f = |p: &Pt| p.show(); f(&any()) }  // any model.Pt.show
pub fn another() -> u8 { use other::*; let p: Pt = any(); p.show() }  // any other.Pt.show
pub fn handed_on() -> u8 { use front::*; let p: Pt = any(); p.show() }  // any model.Pt.show
pub fn name_first() -> u8 { use other::Pt; use model::*; let p: Pt = any(); p.show() }  // any other.Pt.show
pub fn no_glob() -> u8 { let p: Pt = any(); p.show() }  // any Pt.show
pub fn not_in_it() -> u8 { use model::*; let o: Own = any(); o.own() }  // any Own.own
pub fn private_there() -> u8 { use shut::*; let p: Pt = Pt; p.show() }  // Pt.show
pub fn written_here() -> u8 { use far::*; struct Off; impl Off { fn show(&self) -> u8 { 4 } } let p: Off = any(); p.show() }  // any written_here.Off.show
pub fn private_module() -> u8 { use shut::*; let p: deep::In = any(); p.show() }  // any deep.In.show
pub fn open_module() -> u8 { use far::*; let p: deep::In = any(); p.show() }  // any far.deep.In.show
pub fn of_the_crate() -> u8 { use near::*; let p: Pt = any(); p.show() }  // any near.Pt.show
pub fn module_of_the_crate() -> u8 { use near::*; let p: deep::In = any(); p.show() }  // any near.deep.In.show
pub fn block_ended() -> u8 { { use model::*; let p: Pt = any(); p.show(); } let p: Pt = Pt; p.show() }  // any model.Pt.show Pt.show
pub fn inner_block() -> u8 { use model::*; { use other::*; let p: Pt = any(); p.show() } }  // any other.Pt.show
pub fn asked_from_outside() -> u8 { let p = { use model::*; let q: Pt = any(); q }; p.show() }  // any model.Pt.show
pub fn in_a_macro() { use model::*; assert!(Pt { x: 1 }.show() == 1); }  // model.Pt.show
pub fn a_path() -> u8 { use crate::*; let p: other::Pt = any(); p.show() }  // any other.Pt.show
pub fn of_another_crate() -> u8 { use std::collections::*; let p: Pt = any(); let m: HashMap<u8, Pt> = any(); m[&1].show() + p.show() }  // any Pt.show
pub fn of_an_outside_enum(o: std::cmp::Ordering) -> Pt { use std::cmp::Ordering::*; match o { Less => any(), _ => Pt::made() } }  // any Pt.made
pub fn outside_and_own() -> u8 { use model::*; { use std::fmt::*; let p: Pt = any(); p.show() } }  // any model.Pt.show
pub fn of_an_enum() -> u8 { use model::Kind::*; let p: crate::Pt = any(); p.show() }  // any Pt.show
"""


def test_a_type_from_a_glob_in_a_function_is_known(tmp_path: Path) -> None:
    rustc = shutil.which("rustc")
    if rustc:
        (tmp_path / "judge.rs").write_text(SOURCE)
        run = [rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "judge.rs")]
        subprocess.run(run, check=True, capture_output=True, timeout=60)
    manifest = '[package]\nname = "globs"\nversion = "0.1.0"\nedition = "2021"\n'
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": manifest, "src/lib.rs": SOURCE})
    expected = {m[1]: set(m[2].split()) for m in re.finditer(r"^pub fn (\w+)\([^\n]*// (.+)$", SOURCE, re.M)}
    found: dict[str, set[str]] = {name: set() for name in expected}
    built = set()
    for edge in graph.iter_edges():
        source, target = edge.source_id.split(":")[1], edge.target_id.split(":")[1]
        if edge.type == EdgeType.CALLS and source in found:
            found[source].add(target)
        if edge.type == EdgeType.USES_TYPE:
            built.add((source, target))
    assert found == expected
    assert ("literal", "model.Pt") in built
