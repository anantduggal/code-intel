"""From Go source to the answer: who calls a method through an interface, as `callers`, `impact` and `trace` say it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.advanced.trace import trace
from code_intel.cli_graph.queries import callers_data, impact_data
from code_intel.db import KuzuAdapter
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
    with KuzuAdapter(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        for method, callers in {"Tape.Load": {"Named", "InPlace", "Again"}, "Log.Write": {"Outside"}}.items():
            node = f"a.go:{method}:Method"
            expected = {f"a.go:{name}:Function" for name in callers}
            assert {c["id"] for c in callers_data(db, node)["callers"]} == expected
            assert impact_data(db, node)["counts"]["likely_affected"] >= len(expected)
            for caller in expected:
                assert [h.node.id for h in trace(db, caller, node).paths[0].hops] == [caller, node]
