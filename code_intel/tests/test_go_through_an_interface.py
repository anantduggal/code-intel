"""From Go source to the answer: who calls a method through an interface, as `callers`, `impact` and `trace` say it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.advanced.trace import trace
from code_intel.cli_graph.queries import callers_data, impact_data
from code_intel.db import GraphStore
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")

SOURCE = """
    package app

    import "io"

    type Store interface{ Load() int }

    type Tape struct{}

    func (Tape) Load() int { return 1 }

    type Log struct{ io.Writer }

    func (Log) Write(b []byte) (int, error) { return 0, nil }

    func Named(s Store) int { return s.Load() }

    func InPlace(x any) int { return x.(interface{ Load() int }).Load() }

    func Again(x any) int { return x.(interface{ Load() int }).Load() }

    func Outside(w io.Writer) { w.Write(nil) }

    func Other(l Log) int { return 0 }
"""


def test_each_caller_through_an_interface_is_named(tmp_path: Path) -> None:
    graph = link_module(tmp_path, {"a.go": SOURCE})
    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        for method, callers in {"Tape.Load": {"Named", "InPlace", "Again"}, "Log.Write": {"Outside"}}.items():
            node = f"a.go:{method}:Method"
            expected = {f"a.go:{name}:Function" for name in callers}
            assert {c["id"] for c in callers_data(db, node)["callers"]} == expected
            assert impact_data(db, node)["counts"]["likely_affected"] >= len(expected)
            for caller in expected:
                assert [h.node.id for h in trace(db, caller, node).paths[0].hops] == [caller, node]


HANDED = """
    package app

    type Render interface{ Render() error }

    type YAML struct{}

    func (YAML) Render() error { return nil }

    type JSON struct{}

    func (JSON) Render() error { return nil }

    type Base struct{}

    func (*Base) Render() error { return nil }

    type Engine struct{ Base }

    type Wider interface{ Render() error; Close() }

    type File struct{}

    func (File) Render() error { return nil }
    func (File) Close() {}

    func write(r Render) { _ = r.Render() }

    func yaml() { write(YAML{}) }

    func engine() Render { return &Engine{} }

    func asWider(w Wider) { write(w) }

    func value(r Render) func() error { return r.Render }
"""
#: Whose method each function depends on directly: that of the type it hands over, and the interface's. `write` calls, and `value` gives the
#: interface's method on, on whatever is in there; so does `asWider`, of the types that fit the wider one.
USERS = {
    "YAML.Render": {"yaml", "write", "value"},
    "JSON.Render": {"write", "value"},
    "Base.Render": {"engine", "write", "value"},
    "File.Render": {"asWider", "write", "value"},
    "Render.Render": {"yaml", "engine", "asWider", "write", "value"},
}


def test_who_changes_the_interface_breaks_each_place_that_hands_a_value_over(tmp_path: Path) -> None:
    graph = link_module(tmp_path, {"a.go": HANDED})
    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        surely = impact_data(db, "a.go:Render.Render:Method", depth=1)["tiers"]["will_break"]
    assert {"yaml", "engine", "asWider", "write", "value"} <= {s["name"] for s in surely}


def test_a_value_of_a_known_type_is_handed_over_for_that_type_alone(tmp_path: Path) -> None:
    graph = link_module(tmp_path, {"a.go": HANDED})
    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        found = {}
        for method in USERS:
            node = f"a.go:{method}:Method"
            tiers = impact_data(db, node, depth=1)["tiers"]
            found[method] = {s["name"] for some in tiers.values() for s in some if s["kind"] == "Function"}
    assert found == USERS
