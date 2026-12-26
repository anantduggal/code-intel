"""A method is told dead only where no call can mean it: one on a value whose type nobody knows may be its call."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_review_checks import review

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
macro_rules! feature { ($meta:meta => $($item:item)*) => { $(#[cfg($meta)] $item)* }; }
feature! {
    unix =>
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


CARGO = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n'
SHOP = """\
use std::ops::{Deref, Neg};
pub struct Cart;
pub struct Order;
#[derive(Clone)]
pub struct Pair<T>(pub T);
pub struct Wrap(pub Cart);
impl Deref for Wrap { type Target = Cart; fn deref(&self) -> &Cart { &self.0 } }
impl std::fmt::Display for Order {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result { f.write_str("o") }
}
impl Neg for Order { type Output = Cart; fn neg(self) -> Cart { Cart } }
#[cfg(unix)]
pub type Id = String;
#[cfg(not(unix))]
pub type Id = Cart;
pub struct Shelf { #[cfg(unix)] pub on: String, #[cfg(not(unix))] pub on: Cart }
#[cfg(unix)]
pub fn first() -> String { String::new() }
#[cfg(not(unix))]
pub fn first() -> Cart { Cart }
"""
LOST = """\
impl ToString for Cart { fn to_string(&self) -> String { String::new() } }
impl Clone for Cart { fn clone(&self) -> Self { Cart } }
impl std::iter::Product<u8> for Cart { fn product<I: Iterator<Item = u8>>(_: I) -> Self { Cart } }
impl Cart { pub fn items(&self) -> u8 { 1 } pub fn is_empty(&self) -> bool { true } }
pub trait Loud { fn loud(&self) -> u8; }
impl Loud for u8 { fn loud(&self) -> u8 { 1 } }
"""
# Behind each function: `misses` what Cart loses, by rustc, in one build at least; `unsure`: it does not, and review names it, for it cannot tell.
USERS = """\
use shop::*;
use std::rc::Rc;
mod shop;
mod given;
fn own(c: Cart) -> String { c.to_string() }  // misses
fn boxed(c: Box<Cart>) -> String { c.to_string() }  // misses
fn behind(c: Rc<Wrap>) -> String { c.to_string() }  // misses
fn inherent(c: Rc<Wrap>) -> u8 { c.items() }  // misses
fn two(c: Cart, n: u8) -> String { n.to_string() + &c.to_string() }  // misses
fn minus(o: Order) -> String { (-o).to_string() }  // misses
fn copies(v: Vec<Cart>) -> Vec<Cart> { v.clone() }  // misses
fn pair(p: Pair<Cart>) -> Pair<Cart> { p.clone() }  // misses
fn total(v: Vec<u8>) -> Cart { v.into_iter().product() }  // misses
fn loud(n: u8) -> u8 { n.loud() }  // misses
fn by_path(n: u8) -> (String, fn(&Cart) -> String) { (n.to_string(), Cart::to_string) }  // misses
fn turned() -> String { given::it().to_string() }  // misses
fn ids(v: Vec<Id>) -> Vec<Id> { v.clone() }  // misses
fn on(s: Shelf) -> String { s.on.to_string() }  // misses
fn taken(s: Shelf) -> String { let Shelf { on } = s; on.to_string() }  // misses
fn chosen() -> String { let f = first(); f.to_string() }  // misses
fn local() -> String { #[cfg(unix)] let x = 1u8; #[cfg(not(unix))] let x = Cart; x.to_string() }  // misses
fn order(o: Order) -> String { o.to_string() }
fn text(s: &str) -> String { s.to_string() }
fn number(v: Vec<u8>) -> String { v[0].to_string() }
fn words(v: Vec<Option<String>>) -> Vec<Option<String>> { v.clone() }
fn cards(p: Pair<Order>) -> Pair<Order> { p }
fn many(v: Vec<Cart>) -> bool { v.is_empty() }
fn any<T: ToString>(x: T) -> String { x.to_string() }  // unsure
fn lent(c: Rc<Cart>) -> Rc<Cart> { c.clone() }  // unsure
fn main() {}
"""
NEW = """\
fn another(n: Vec<u8>) -> String { n[0].to_string() }
fn first_of_its_kind(n: Vec<i64>) -> String { n[0].to_string() }  // unsure
"""


def _marked(source: str) -> set[int]:
    return {i for i, line in enumerate(source.splitlines(), 1) if "// misses" in line or "// unsure" in line}


def test_a_method_that_goes_is_missed_only_where_its_type_has_a_part_in_the_call(git_repo) -> None:
    repo = git_repo("shop")
    before = {
        "Cargo.toml": CARGO,
        "src/main.rs": USERS,
        "src/shop.rs": SHOP + LOST,
        "src/given.rs": "pub fn it() -> crate::Cart { crate::Cart }\n",
    }
    for path, text in before.items():
        repo.write(path, text)
    repo.commit("start")
    repo.write("src/shop.rs", SHOP)
    repo.write("src/given.rs", "pub struct Out;\npub fn it() -> crate::Pair<u8> { crate::Pair(1) }\n")
    repo.write("src/main.rs", USERS + NEW)
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    can = {int(at.rpartition(":")[2]) for f in findings for at in f.facts.get("may_be", ()) if at.startswith("src/main.rs:")}
    assert {e.line for f in findings for e in f.evidence if e.path == "src/main.rs"} | can == _marked(USERS + NEW)
    assert can == {
        10,
        11,
        12,
        13,
        15,
        17,
        20,
        28,
        29,
        32,
    }  # no link leads from these, ``(-o).to_string()``: the word is there, and that is no error


def test_what_a_derive_gives_is_not_gone(git_repo) -> None:
    """clippy, derivable_impls. The derive of a type with a parameter asks more: a `Cart` has no `Clone`, so rustc refuses `shared` now."""
    by_hand = """\
impl Default for Hint { fn default() -> Self { Hint::Any } }
impl<T> Clone for Shared<T> { fn clone(&self) -> Self { Shared(self.0.clone()) } }
"""
    types = "pub struct Cart;\n{}pub enum Hint {{ {}Any, Other }}\n{}pub struct Shared<T>(pub std::rc::Rc<T>);\n"
    repo = git_repo("derived")
    repo.write("Cargo.toml", CARGO)
    user = "use crate::hint::*;\npub fn any() -> Hint { Hint::default() }\npub fn shared(s: Shared<Cart>) -> Shared<Cart> { s.clone() }\n"
    repo.write("src/lib.rs", "mod hint;\nmod user;\n")
    repo.write("src/user.rs", user)
    repo.write("src/hint.rs", types.format("", "", "") + by_hand)
    repo.commit("start")
    repo.write("src/hint.rs", types.format("#[derive(Default)]\n", "#[default] ", "#[derive(Clone)]\n"))
    findings = [f for f in review(repo.path).findings if f.rule == "removed-still-referenced"]
    assert {(e.path, e.line) for f in findings for e in f.evidence} == {("src/user.rs", 3)}


def test_that_another_build_has_another_type_makes_no_link_less_certain(tmp_path: Path) -> None:
    source = """\
use std::ops::Neg;
pub struct A;
impl A { pub fn go(&self) {} }
impl Neg for A { type Output = A; fn neg(self) -> A { self } }
#[cfg(unix)]
pub type Shared = std::sync::Arc<A>;
#[cfg(not(unix))]
pub type Shared = std::rc::Rc<A>;
pub struct Shelf { #[cfg(unix)] on: std::sync::Arc<A>, #[cfg(not(unix))] on: std::rc::Rc<A> }
#[cfg(unix)]
pub fn open() -> Result<A, u8> { Ok(A) }
#[cfg(not(unix))]
pub fn open() -> Result<A, u16> { Ok(A) }
fn plain(a: A) { a.go(); }
fn minus(a: A) { (-a).go(); }
fn alias(a: Shared) { a.go(); }
fn field(s: Shelf) { s.on.go(); }
fn result() { open().unwrap().go(); }
fn local() { #[cfg(unix)] let a = Box::new(A); #[cfg(not(unix))] let a = A; a.go(); }
"""
    graph = build_graph(tmp_path, {"Cargo.toml": CARGO, "src/lib.rs": source})
    sure = {e.source_id.split(":")[1]: e.confidence for e in graph.iter_edges() if e.type == EdgeType.CALLS and ":A.go:" in e.target_id}
    assert sure == dict.fromkeys(("plain", "minus", "alias", "field", "result", "local"), sure["plain"])


def test_an_update_says_what_a_call_is_made_on_as_a_whole_build_does(tmp_path: Path) -> None:
    """What `given::it()` gives changes in another file than the call."""
    others = {f"src/bin/t{n}.rs": "fn main() {}\n" for n in range(20)}  # an update that has to do most files again is a whole build
    main = 'mod given;\nfn a() -> String { given::it().to_string() }\nfn b() -> String { "b".to_string() }\nfn main() {}\n'
    files = {"Cargo.toml": CARGO, "src/main.rs": main, "src/given.rs": "pub fn it() -> String { String::new() }\n", **others}
    now = "pub fn it() -> Vec<u8> { vec![] }\n"
    before = build_graph(tmp_path / "a", files)
    repo, db = tmp_path / "a" / "repo", tmp_path / "a" / "out" / "graph.db"
    (repo / "src/given.rs").write_text(now)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "now"], cwd=repo, check=True)
    said = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--incremental", "--json"])
    assert said.exit_code == 0 and '"mode": "incremental"' in said.output, said.output

    def made_on(graph: KnowledgeGraph) -> dict[str, list[int]]:
        file = graph.get_node("src/main.rs:main.rs:File")
        assert file is not None and file.metadata is not None
        return file.metadata["made_on"]["to_string"]

    assert made_on(before) == {"String": [2], "str": [3]}
    assert (
        made_on(load_graph(db.parent))
        == made_on(build_graph(tmp_path / "b", files | {"src/given.rs": now}))
        == {"Vec<u8>": [2], "str": [3]}
    )
