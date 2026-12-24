"""`Error::from(err)` where nobody can say what `err` is: certain where the project has one impl and nothing in it writes another."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

ONE = "pub struct Io; impl From<Io> for Fault { fn from(_: Io) -> Self { todo!() } }\npub fn load() { let e = outside::read(); let _ = Fault::from(e); }\n"


@pytest.mark.parametrize(
    ("fault", "more", "sure"),
    [
        ("pub struct Fault;", "", 1.0),
        ("#[derive(Debug, Clone, serde::Serialize)] pub struct Fault;", "", 1.0),
        ("pub struct Fault;", 'macro_rules! say { ($e:expr) => { println!("{}", $e) }; }', 1.0),
        ("pub struct Fault;", "impl From<u8> for Fault { fn from(_: u8) -> Self { todo!() } }", 0.5),
        (
            "pub struct Fault;",
            "macro_rules! each { ($($t:ty),*) => { $( impl From<$t> for Fault { fn from(_: $t) -> Self { todo!() } } )* }; }",
            0.5,
        ),
        ("#[derive(thiserror::Error)] pub enum Fault { #[error(transparent)] Fmt(#[from] outside::Fmt) }", "", 0.5),
        ("#[derive(derive_more::From)] pub struct Fault(u8);", "", 0.5),
    ],
    ids=["one", "other derives", "another macro", "two", "a macro writes them", "#[from]", "derive(From)"],
)
def test_the_one_impl_is_certain_where_nothing_writes_another(tmp_path: Path, fault: str, more: str, sure: float) -> None:
    manifest = '[package]\nname = "one"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\noutside = "1"\n'
    graph = build_graph(tmp_path, {"Cargo.toml": manifest, "src/lib.rs": f"{fault}\n{more}\n{ONE}"})
    target = "src/lib.rs:<Fault as From<Io>>.from:Method"
    found = [e.confidence for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.target_id == target]
    assert found == [sure]
