"""A Deref chain may prove a typed receiver without exposing ordinary methods on a raw pointee."""

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.db import GraphStore
from code_intel.tests.differential import Repo, build, stored_db_diff
from code_intel.tests.graph_fixture import build_graph

MANIFEST = '[package]\nname="sample"\nversion="0.1.0"\nedition="2021"\n'
RAW = """
use std::ops::Deref;
struct View<T>(T);
impl<T> Deref for View<T> {
    type Target = *const T;
    fn deref(&self) -> &Self::Target { panic!() }
}
struct Entry;
impl Entry { fn title(&self) {} }
fn run(item: View<Entry>) { item.title(); }
"""
CHAIN = """
use std::ops::Deref;
struct Outer<T>(Handle<T>);
impl<T> Deref for Outer<T> {
    type Target = Handle<T>;
    fn deref(&self) -> &Self::Target { &self.0 }
}
struct Handle<T>(Inner<T>);
impl<T> Deref for Handle<T> {
    type Target = Inner<T>;
    fn deref(&self) -> &Self::Target { &self.0 }
}
struct Inner<T>(T);
impl<T> Deref for Inner<T> {
    type Target = *const *mut *const T;
    fn deref(&self) -> &Self::Target { panic!() }
}
trait Base { fn title(self: Handle<Self>); }
trait Child: Base {}
fn read<T>() -> Option<Outer<T>> { None }
fn run() {
    let Some(item) = read::<Box<dyn Child>>() else { return };
    item.title();
}
"""


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (RAW, None),
        (RAW.replace("*const T", "Box<*const T>"), None),
        (RAW.replace("*const T", "Box<*mut T>").replace("title", "is_null"), None),
        (RAW.replace("*const T", "Box<T>"), "Entry.title"),
        (CHAIN.replace("Handle<Self>", "Handle<*const Self>"), None),
        (CHAIN.replace("Handle<Self>", "Handle<*mut Self>"), None),
        ("type Ptr<T> = *const T;\n" + RAW.replace("*const T", "Ptr<T>"), None),
        (RAW.replace("*const T", "T"), "Entry.title"),
        (RAW + "impl<T> View<T> { fn title(&self) {} }", "View.title"),
        (CHAIN, "Base.title"),
        ("trait Other {}\n" + CHAIN.replace("self: Handle<Self>", "self: Handle<Box<dyn Other>>"), None),
        (CHAIN.replace("self: Handle<Self>", "&self"), None),
        (CHAIN.replace("self: Handle<Self>", "self: Outer<Handle<Self>>"), None),
        (CHAIN.replace("Deref for Outer", "Unknown for Outer"), None),
    ],
)
def test_receiver_chain(tmp_path: Path, source: str, target: str | None) -> None:
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/lib.rs": source})
    assert {
        e.target_id.split(":")[1]
        for e in graph.get_edges(EdgeType.CALLS, "src/lib.rs:run:Function")
        if ".title:" in e.target_id or ".is_null:" in e.target_id
    } == ({target} if target else set())


def test_deref_target_changes(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "project")
    repo.write("Cargo.toml", MANIFEST)
    repo.write("src/lib.rs", RAW.replace("*const T", "T"))
    repo.commit("direct")
    db = tmp_path / "updated/graph.db"
    build(repo.path, db, incremental=False)
    repo.write("src/lib.rs", RAW)
    repo.commit("through a pointer")
    build(repo.path, db, incremental=True)
    fresh = tmp_path / "fresh/graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(db, fresh)
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        assert not store.query("SELECT source_id FROM CodeRelation WHERE type = 'CALLS' AND target_id LIKE '%:Entry.title:Method'")


@pytest.mark.parametrize(
    ("parameter", "body", "expected"),
    [
        ("p: *const Entry", "Box::new(&*p).title()", "Entry.title"),
        ("p: *const Entry", "Arc::new(&*p).title()", "Entry.title"),
        ("p: *mut Entry", "Rc::new(&mut *p).title()", "Entry.title"),
        ("p: *const Entry", "Pin::new(&*p).title()", "Entry.title"),
        ("p: *const Entry", "Mutex::new(&*p).lock().unwrap().title()", "Entry.title"),
        ("p: *const Entry", "RefCell::new(&*p).borrow().title()", "Entry.title"),
        ("p: *const Entry", "Box::new(*p).title()", "Entry.title"),
        ("h: Holder", "Arc::new(&*h.p).title()", "Entry.title"),
        ("e: &Entry", "Box::new(&*(e as *const Entry)).title()", "Entry.title"),
        ("p: *const *const Entry", "Box::new(&**p).title()", "Entry.title"),
        ("p: *const *const Entry", "Box::new(*p).is_null()", None),
        ("p: &*const Entry", "(*p).is_null()", None),
        ("p: *const Entry", "p.is_null()", None),
        ("p: *const Entry", "let b = Box::new(&*p); p.is_null(); b.title()", "Entry.title"),
        ("p: *const Entry", "Box::new(*p).show()", "Show"),
    ],
)
def test_follow_raw_pointer(tmp_path: Path, parameter: str, body: str, expected: str | None) -> None:
    source = (
        """
use std::{sync::{Arc, Mutex}, rc::Rc, cell::RefCell, pin::Pin};
#[derive(Clone, Copy)] struct Entry;
struct Holder { p: *const Entry }
impl Entry { fn title(&self) -> bool { true } fn is_null(&self) -> bool { false } }
trait Show { fn show(&self) -> bool; }
impl Show for Box<Entry> { fn show(&self) -> bool { true } }
impl Show for Box<Holder> { fn show(&self) -> bool { false } }
"""
        + f"fn run({parameter}) -> bool {{ unsafe {{ {body} }} }}"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/lib.rs": source})
    edges = [
        e
        for e in graph.get_edges(EdgeType.CALLS, "src/lib.rs:run:Function")
        if any(s in e.target_id for s in (".title:", ".is_null:", ".show"))
    ]
    if expected is None:
        assert not edges
    else:
        (edge,) = edges
        assert expected in edge.target_id
        assert edge.confidence >= 0.8


@pytest.mark.parametrize("value", ["p", "Box::new(p)", "(*p)"])
def test_pointer_trait_impl(tmp_path: Path, value: str) -> None:
    source = (
        """
struct Entry;
trait Show { fn show(&self); }
impl Show for *const Entry { fn show(&self) {} }
impl Show for Entry { fn show(&self) {} }
"""
        + f"unsafe fn run(p: *const Entry) {{ {value}.show(); }}"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/lib.rs": source})
    edges = [e for e in graph.get_edges(EdgeType.CALLS, "src/lib.rs:run:Function") if ".show" in e.target_id]
    assert len({e.target_id for e in edges}) == 2
    assert all(e.confidence == 0.6 for e in edges)


def test_pointer_keeps_trait_default(tmp_path: Path) -> None:
    source = """
struct Entry;
trait Go: Sized { fn go(self) {} }
impl Go for *const Entry {}
fn run(p: *mut Entry) { p.go(); }
"""
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/lib.rs": source})
    assert any("Go.go:" in e.target_id for e in graph.get_edges(EdgeType.CALLS, "src/lib.rs:run:Function"))
