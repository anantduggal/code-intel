"""What a method of a generic type gives, called through an `Arc`, a `Box`, a guard or any type that derefs to it."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

# Behind each function: what it calls. `Handle<T>` has a T of its own and derefs to a `Reg<User>`: its T is not the one of `Reg<T>`.
SOURCE = """\
#![allow(dead_code)]
use std::{ops::Deref, rc::Rc, sync::Arc};
pub struct User; impl User { pub fn rename(&self) -> u8 { 1 } }
pub struct Order; impl Order { pub fn rename(&self) -> u8 { 2 } }
pub struct Reg<T> { all: Vec<T> }
impl<T> Reg<T> {
    pub fn first(&self) -> Option<&T> { self.all.first() }
    pub fn sorted(self) -> Self { self }
    pub fn each<F: Fn(&T) -> u8>(&self, f: F) -> u8 { f(&self.all[0]) }
    pub fn all(&self) -> &Vec<T> { &self.all }
    pub async fn load(&self) -> Option<&T> { self.all.first() }
}
pub trait Last<T> { fn last(&self) -> Option<&T>; }
impl<T> Last<T> for Reg<T> { fn last(&self) -> Option<&T> { self.all.last() } }
pub struct Handle<T> { users: Reg<User>, own: T }
impl<T> Handle<T> { pub fn own(&self) -> &T { &self.own } }
impl<T> Deref for Handle<T> { type Target = Reg<User>; fn deref(&self) -> &Reg<User> { &self.users } }
pub struct Guard<'a, T: ?Sized> { held: &'a T }
impl<T: ?Sized> Deref for Guard<'_, T> { type Target = T; fn deref(&self) -> &T { self.held } }
pub fn plain(r: Reg<User>) -> u8 { r.first().unwrap().rename() }  // Reg.first User.rename
pub fn arc(r: Arc<Reg<User>>) -> u8 { r.first().unwrap().rename() }  // Reg.first User.rename
pub fn lent(r: &Arc<Reg<User>>) -> u8 { if let Some(u) = r.first() { u.rename() } else { 0 } }  // Reg.first User.rename
pub fn rc_box(r: Rc<Box<Reg<User>>>) -> u8 { r.first().unwrap().rename() }  // Reg.first User.rename
pub fn itself(r: Box<Reg<User>>) -> u8 { r.sorted().first().unwrap().rename() }  // Reg.sorted Reg.first User.rename
pub fn looped(r: Arc<Reg<User>>) -> u8 { let mut n = 0; for u in r.all() { n += u.rename(); } n }  // Reg.all User.rename
pub fn closure(r: Arc<Reg<User>>) -> u8 { r.each(|u| u.rename()) }  // Reg.each User.rename
pub async fn awaited(r: Arc<Reg<User>>) -> u8 { r.load().await.unwrap().rename() }  // Reg.load User.rename
pub fn by_trait(r: Arc<Reg<User>>) -> u8 { r.last().unwrap().rename() }  // <Reg as Last<T>>.last User.rename
pub fn guarded(r: Guard<'_, Reg<User>>) -> u8 { r.first().unwrap().rename() }  // Reg.first User.rename
pub fn another_t(h: Handle<Order>) -> u8 { h.first().unwrap().rename() }  // Reg.first User.rename
pub fn another_t_closure(h: Handle<Order>) -> u8 { h.each(|u| u.rename()) }  // Reg.each User.rename
pub fn another_t_arc(h: Arc<Handle<Order>>) -> u8 { h.first().unwrap().rename() }  // Reg.first User.rename
pub fn its_own_t(h: Arc<Handle<Order>>) -> u8 { h.own().rename() }  // Handle.own Order.rename
pub fn own_clone(r: Arc<Reg<User>>) -> u8 { r.clone().first().unwrap().rename() }  // Reg.first User.rename
pub fn by_path(r: Arc<Reg<User>>) -> u8 { Arc::clone(&r).first().unwrap().rename() }  // Reg.first User.rename
"""


def test_a_method_gives_what_the_type_that_has_it_says(tmp_path: Path) -> None:
    rustc = shutil.which("rustc")
    if rustc:
        (tmp_path / "judge.rs").write_text(SOURCE)
        run = [rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "judge.rs")]
        subprocess.run(run, check=True, capture_output=True, timeout=60)
    manifest = '[package]\nname = "through"\nversion = "0.1.0"\nedition = "2021"\n'
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": manifest, "src/lib.rs": SOURCE})
    expected = {
        m[1]: set(re.findall(r"<[^ ]+ as [^ ]+|[^ ]+", m[2])) for m in re.finditer(r"^pub (?:async )?fn (\w+).*// (.+)$", SOURCE, re.M)
    }
    found: dict[str, set[str]] = {name: set() for name in expected}
    for edge in graph.iter_edges():
        source, target = edge.source_id.split(":")[1], edge.target_id.split(":")[1]
        if edge.type == EdgeType.CALLS and source in found:
            found[source].add(target)
    assert found == expected


def test_a_pinned_value_is_what_was_pinned(tmp_path: Path) -> None:
    """``tokio::pin!(taken)`` puts a `Pin` around the value under the same name; only that has an ``as_mut``, for `Take` has none."""
    source = """use std::{future::Future, pin::Pin, task::{Context, Poll}};
pub struct Take { n: u32 }
impl Take { pub fn more(self: Pin<&mut Self>) -> u32 { 1 } }
impl Future for Take { type Output = u32; fn poll(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<u32> { Poll::Ready(self.n) } }
pub struct Own; impl Own { pub fn as_mut(&mut self) -> &mut Take { todo!() } pub fn more(&self) {} }
pub fn pinned(taken: Take, cx: &mut Context<'_>) { tokio::pin!(taken); let _ = taken.as_mut().poll(cx); taken.as_mut().more(); }
pub fn own(mut own: Own) { own.as_mut().n = 2; let _ = own.as_mut().n; own.more(); }
"""
    manifest = '[package]\nname = "kit"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\ntokio = "1"\n'
    graph = build_graph(tmp_path, {"Cargo.toml": manifest, "src/lib.rs": source})
    calls = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.iter_edges() if e.type == EdgeType.CALLS}
    assert calls == {("pinned", "<Take as Future>.poll"), ("pinned", "Take.more"), ("own", "Own.as_mut"), ("own", "Own.more")}
