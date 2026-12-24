"""The names that the sides of an or-pattern bind: rustc demands the same names with the same types on each (E0408, E0308)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

# Behind each function: what it calls. `outside::Other` is of another crate, so what it holds is not known.
SOURCE = """\
#![allow(dead_code)]
#[derive(Clone)] pub struct Route; impl Route { pub fn call(&self) -> u8 { 1 } pub fn is_open(&self) -> bool { true } }
#[derive(Clone)] pub struct Key; impl Key { pub fn id(&self) -> u8 { 2 } }
#[derive(Clone)] pub enum End { Default(Route), Service(Route), Named { route: Route, key: Key }, Two(Key, Route), None }
fn route() -> Key { Key }
impl End { pub fn of_self(&self) -> u8 { match self { Self::Default(route) | Self::Service(route) => route.call(), _ => 0 } } }  // Route.call
pub fn two(e: End) -> u8 { match e { End::Default(r) | End::Service(r) => r.call(), _ => 0 } }  // Route.call
pub fn three(e: &End) -> u8 { match e { End::Default(r) | End::Service(r) | End::Two(_, r) => r.call(), _ => 0 } }  // Route.call
pub fn two_names(e: End) -> u8 { match e { End::Named { route, key } | End::Two(key, route) => route.call() + key.id(), _ => 0 } }  // Route.call Key.id
pub fn nested(e: (End, Key)) -> u8 { match e { (End::Default(r) | End::Service(r), k) => r.call() + k.id(), _ => 0 } }  // Route.call Key.id
pub fn wrapped(e: Option<End>) -> u8 { match e { Some(End::Default(r) | End::Service(r)) => r.call(), _ => 0 } }  // Route.call
pub fn guarded(e: &End) -> bool { match e { End::Default(r) | End::Service(r) if r.is_open() => true, _ => false } }  // Route.is_open
pub fn in_if_let(e: End) -> u8 { if let End::Default(r) | End::Service(r) = e { r.call() } else { 0 } }  // Route.call
pub fn in_while_let(mut e: End) -> u8 { while let End::Default(ref r) | End::Service(ref r) = e { r.call(); e = End::None; } 0 }  // Route.call
pub fn in_let_else(e: End) -> u8 { let (End::Default(r) | End::Service(r)) = e else { return 0 }; r.call() }  // Route.call
pub fn in_let(e: Result<Route, Route>) -> u8 { let (Ok(r) | Err(r)) = e; r.call() }  // Route.call
pub fn in_closure(e: Vec<Result<Route, Route>>) -> u8 { e.iter().map(|(Ok(r) | Err(r))| r.call()).sum() }  // Route.call
pub fn in_for(e: Vec<Result<Route, Route>>) -> u8 { let mut n = 0; for (Ok(r) | Err(r)) in &e { n += r.call(); } n }  // Route.call
pub fn asked(e: &End) -> bool { matches!(e, End::Default(r) | End::Service(r) if r.is_open()) }  // Route.is_open
pub fn after(e: End, r: Key) -> u8 { match e { End::Default(r) | End::Service(r) => { r.call(); } _ => {} } r.id() }  // Route.call Key.id
pub fn hides_a_function(e: End) -> u8 { match e { End::Default(route) | End::Service(route) => { let _ = route.call(); 1 } _ => route().id() } }  // Route.call route Key.id
"""
OUTSIDE = "pub fn unknown_first(e: E) -> u8 { match e { outside::Other(r) | End::Default(r) => r.call(), _ => 0 } }  // Route.call\n"


def test_the_first_side_that_gives_a_type_gives_it(tmp_path: Path) -> None:
    rustc = shutil.which("rustc")
    if rustc:
        (tmp_path / "judge.rs").write_text(SOURCE)
        run = [rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "judge.rs")]
        subprocess.run(run, check=True, capture_output=True, timeout=60)
    manifest = '[package]\nname = "sides"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\noutside = "1"\n'
    text = SOURCE + OUTSIDE
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": manifest, "src/lib.rs": text})
    expected = {m[1]: set(m[2].split()) for m in re.finditer(r"pub fn (\w+)\([^\n]*// (.+)$", text, re.M)}
    found: dict[str, set[str]] = {name: set() for name in expected}
    for edge in graph.iter_edges():
        source, target = edge.source_id.split(":")[1].rsplit(".", 1)[-1], edge.target_id.split(":")[1]
        if edge.type == EdgeType.CALLS and source in found:
            found[source].add(target)
    assert found == expected
