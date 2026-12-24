"""A method is told dead only where no call can mean it: one on a value whose type nobody knows may be its call."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

# Behind each function: what dead code says of it. What is alive has its link; `suspected` runs, and nobody knows from where; `dead` never runs.
SOURCE = """\
#![allow(dead_code, unconditional_recursion)]
use std::{cell::LazyCell, pin::Pin, ptr::NonNull, sync::LazyLock};
static CFG: LazyLock<C> = LazyLock::new(|| C);
struct C;
impl C {
    fn by_static(&self) -> u8 { 1 }  // alive
}
struct A;
impl A {
    fn by_pin(&self) -> u8 { 1 }  // alive
    fn by_lazy(&self) -> u8 { 2 }  // alive
    fn by_nonnull(&self) -> u8 { helper() }  // suspected
    fn by_pointer(&self, _n: u8) -> u8 { 4 }  // alive
    fn by_a_maker(&self) -> u8 { 4 }  // alive
    fn by_a_field(&self) -> u8 { 4 }  // alive
    fn by_self_as_argument(&self, _n: u8) -> u8 { 5 }  // suspected
    fn as_a_value(&self) -> u8 { 6 }  // suspected
    fn in_an_inner_macro(&self) -> u8 { 7 }  // suspected
    fn in_a_text_that_is_not_read(&self) -> u8 { 7 }  // suspected
    fn with_a_type<T>(&self) -> u8 { 7 }  // suspected
    fn in_a_table(&self) -> u8 { 7 }  // alive
    fn behind_a_guard(&self) -> u8 { 7 }  // alive
    fn never(&self) -> u8 { 7 }  // dead
    fn in_a_comment_only(&self) -> u8 { 7 }  // dead
    fn other_count(&self, _n: u8) -> u8 { 8 }  // dead
    fn len(&self) -> u8 { 9 }  // dead
    fn push(&self, _n: u8) -> u8 { 10 }  // dead
    fn is_char_boundary(&self, _n: usize) -> u8 { 11 }  // dead
    fn named_by_itself(&self) -> u8 { let a = NonNull::from(self); unsafe { a.as_ref().named_by_itself() } }  // dead
}
fn helper() -> u8 { 3 }  // suspected
fn make() -> A { A }
struct Node { next: NonNull<A> }
struct B;
impl B {
    fn assoc_path() -> u8 { 6 }  // suspected
    fn with_self(&self) -> u8 { 7 }  // alive
    fn in_macro(&self, _x: u8) -> u8 { 8 }  // alive
    fn any_number(&self, _x: u8, _y: u8) -> u8 { 9 }  // suspected
    fn other_path() -> u8 { 10 }  // dead
}
trait Has { type It: Make; }
trait Make { fn made() -> u8; }
struct H;
impl Has for H { type It = B; }
impl Make for B { fn made() -> u8 { 9 } }  // runs
fn ask<T: Has>() -> u8 { T::It::made() }  // alive
struct Wrap<T>(T);
impl Wrap<B> { fn of_wrapped(&self) -> u8 { self.0.with_self() } }  // alive
trait Conv { type Out: Go; }
trait Go { fn go(&self, _n: u8) -> u8; }
impl Go for A { fn go(&self, _n: u8) -> u8 { 1 } }  // runs
impl Conv for u8 { type Out = B; }
impl Conv for u16 { type Out = A; }
impl Go for B { fn go(&self, _n: u8) -> u8 { 1 } }  // runs
trait Slice { fn on_a_slice(&self) -> u8; }
impl Slice for [A] { fn on_a_slice(&self) -> u8 { 1 } }  // runs
trait Every { fn on_every(&self) -> u8; }
impl<T: ToString> Every for T { fn on_every(&self) -> u8 { 1 } }  // runs
macro_rules! feature { (#![$meta:meta] $($item:item)*) => { $(#[cfg($meta)] $item)* }; }
feature! {
    #![unix]
    /// `a.in_a_comment_only()` says "a.in_a_comment_only()"
    pub fn unread(a: &A) -> u8 { a.in_a_text_that_is_not_read() + a.with_a_type::<Vec<u8>>() }
}
macro_rules! table { ($($name:ident: ($text:expr, $value:expr)),*) => { $( let _ = ($text, $value); )* }; }
macro_rules! call { ($on:expr, $($x:expr),*) => { unsafe { $on.as_ref().any_number($($x),*) } }; }
fn main() {
    let mut a = A;
    let p: Pin<&mut A> = Pin::new(&mut a);
    p.by_pin();
    let l = LazyCell::new(|| A);
    l.by_lazy();
    let m = LazyCell::new(make);
    m.by_a_maker();
    let node = Node { next: NonNull::from(&mut a) };
    unsafe { node.next.as_ref().by_a_field(); }
    let n = NonNull::from(&mut a);
    unsafe { n.as_ref().by_nonnull(); n.as_ref().other_count(); }
    let q: *const A = &a;
    unsafe { (*q).by_pointer(1); }
    <u8 as Conv>::Out::assoc_path();
    <u8 as Conv>::Out::other_path(1);
    <u16 as Conv>::Out::by_self_as_argument(&a, 1);
    let f = <u16 as Conv>::Out::as_a_value;
    f(&a);
    CFG.by_static();
    Wrap(B).of_wrapped();
    ask::<H>();
    <u16 as Conv>::Out::go(&a, 1);
    assert_eq!(B.in_macro(1), 8);
    call!(NonNull::from(&mut B), 1, 2);
    let mut v = vec![A];
    v.len();
    v.push(A);
    v.on_a_slice();
    let s = String::new();
    s.is_char_boundary(0);
    s.on_every();
    Some(1).map(|_| {
        macro_rules! again { () => { a.in_an_inner_macro() }; }
        again!()
    });
    table! { one: ("+1b", a.in_a_table()), two: ("+2b", 2) }
    let cell = std::cell::RefCell::new(Some(Box::new(A)));
    let mut guard = cell.borrow_mut();
    if let Some(inside) = guard.as_mut() { inside.behind_a_guard(); }
    unread(&A);
    let twice = |x: u8| x;
    twice.clone();
    (1, 2).clone();
}
"""


def test_dead_is_said_only_where_no_call_can_mean_the_method(tmp_path: Path) -> None:
    rustc = shutil.which("rustc")
    if rustc:  # but for the calls with a wrong number of arguments, which stand here for a method of another type
        good = SOURCE.replace(" n.as_ref().other_count();", "").replace("    <u8 as Conv>::Out::other_path(1);\n", "")
        (tmp_path / "judge.rs").write_text(good)
        run = [rustc, "--edition=2021", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "judge.rs")]
        subprocess.run(run, check=True, capture_output=True, timeout=60)
    manifest = '[package]\nname = "unplaced"\nversion = "0.1.0"\nedition = "2021"\n'
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": manifest, "src/main.rs": SOURCE})
    expected = {m[1]: m[2] for m in re.finditer(r"^.*?\bfn (\w+)(?:<[^>]*>)?\([^\n]*// (\w+)$", SOURCE, re.M)}
    status = {
        n.start_line: (n.metadata or {}).get("dead_status", "alive") for n in graph.iter_nodes() if n.id.endswith((":Method", ":Function"))
    }
    lines = {m[1]: SOURCE[: m.start()].count("\n") + 1 for m in re.finditer(r"^.*?\bfn (\w+)(?:<[^>]*>)?\([^\n]*// (\w+)$", SOURCE, re.M)}
    told = {name: status[lines[name]] for name in expected}
    assert {n: t for n, t in told.items() if expected[n] != "runs"} == {n: e for n, e in expected.items() if e != "runs"}
    assert not [n for n, e in expected.items() if e == "runs" and told[n] == "dead"]
    calls = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.iter_edges() if e.type == EdgeType.CALLS}
    assert {
        ("main", "C.by_static"),
        ("main", "A.by_lazy"),
        ("main", "A.by_a_maker"),
        ("main", "A.by_a_field"),
        ("main", "A.behind_a_guard"),
    } <= calls
    said = next(n.metadata or {} for n in graph.iter_nodes() if n.name == "by_nonnull")
    line = SOURCE[: SOURCE.index("n.as_ref().by_nonnull()")].count("\n") + 1
    assert said["dead_detail"] == "unplaced_call"
    assert said["dead_reason"].startswith(f"not seen in use, but src/main.rs:{line} calls `by_nonnull`")
