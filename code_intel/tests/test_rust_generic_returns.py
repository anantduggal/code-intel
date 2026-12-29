"""Explicit type arguments can determine the receiver of a later call."""

from pathlib import Path

from code_intel.cli_graph.queries import callers_data, impact_data
from code_intel.constants import EdgeType
from code_intel.db import GraphStore
from code_intel.tests.differential import Repo, build, stored_db_diff
from code_intel.tests.graph_fixture import build_graph, store

MANIFEST = '[package]\nname="sample"\nversion="0.1.0"\nedition="2021"\n'
SOURCE = """
trait Issue { fn title(&self); }
trait SubIssue: Issue {}
trait Other { fn title(&self); }
struct Handle<T>(T);
impl<T> std::ops::Deref for Handle<T> {
    type Target = T;
    fn deref(&self) -> &T { &self.0 }
}
struct Input<A>(A);
impl<A> Input<A> {
    fn downcast<T: ?Sized>(&self) -> Option<Handle<Box<T>>> { None }
}
fn pick<'a, const N: usize, A, B: ?Sized>(_: &'a [A; N]) -> Box<B> { panic!() }
fn take<T>() -> T { panic!() }
fn direct() { take::<Box<dyn Issue>>().title(); }
fn later() { pick::<2, _, dyn SubIssue>(&[1, 2]).title(); }
fn nested(input: Input<u8>) {
    let Some(issue) = input.downcast::<dyn SubIssue>() else { return };
    issue.title();
}
fn different(input: Input<u8>) {
    let Some(issue) = input.downcast::<dyn Other>() else { return };
    issue.title();
}
"""
TITLE = "src/lib.rs:Issue.title:Method"


def test_explicit_receiver_through_a_supertrait(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/lib.rs": SOURCE})
    calls = {(e.source_id.split(":")[1], e.target_id) for e in graph.get_edges(EdgeType.CALLS) if ".title:" in e.target_id}
    expected = {"direct", "nested", "later"}
    assert calls == {(name, TITLE) for name in expected} | {("different", "src/lib.rs:Other.title:Method")}
    path = tmp_path / "queries/graph.db"
    store(graph, path)
    with GraphStore(path) as db:
        db.init_db(read_only=True)
        assert {r["name"] for r in callers_data(db, TITLE)["callers"]} == expected
        assert {r["name"] for tier in impact_data(db, TITLE, 1)["tiers"].values() for r in tier} == expected


def test_an_opaque_wrapper_does_not_forward(tmp_path: Path) -> None:
    opaque = SOURCE[: SOURCE.index("impl<T>")] + SOURCE[SOURCE.index("struct Input") :]
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/lib.rs": opaque})
    assert not any(e.target_id == TITLE for e in graph.get_edges(EdgeType.CALLS, "src/lib.rs:nested:Function"))


def test_changed_type_argument_updates_the_receiver(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "project")
    repo.write("Cargo.toml", MANIFEST)
    repo.write("src/lib.rs", SOURCE)
    repo.commit("first receiver")
    db = tmp_path / "updated/graph.db"
    build(repo.path, db, incremental=False)
    repo.write("src/lib.rs", SOURCE.replace("downcast::<dyn SubIssue>", "downcast::<dyn Other>"))
    repo.commit("another receiver")
    build(repo.path, db, incremental=True)
    fresh = tmp_path / "fresh/graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(db, fresh)
    with GraphStore(db) as adapter:
        adapter.init_db(read_only=True)
        assert {r["name"] for r in callers_data(adapter, "src/lib.rs:Other.title:Method")["callers"]} == {"nested", "different"}


def test_type_arguments_belong_to_the_caller(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": MANIFEST,
        "src/lib.rs": """
mod factory;
struct Local;
impl Local { fn play(&self) {} }
fn run() { factory::make::<Local>().play(); }
""",
        "src/factory.rs": """
pub struct Local;
impl Local { pub fn play(&self) {} }
pub fn make<T>() -> T { panic!() }
""",
    }
    graph = build_graph(tmp_path, files)
    assert {e.target_id for e in graph.get_edges(EdgeType.CALLS, "src/lib.rs:run:Function")} == {
        "src/factory.rs:make:Function",
        "src/lib.rs:Local.play:Method",
    }
