"""What docs/go.md says about dead code and under "Limits", one case for each sentence that no other test holds up."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module
from pipeline.dead_code import detect_dead_code

pytest.importorskip("tree_sitter_go")

SHOP = """
    package shop
    import ("example.com/other"; "example.com/web")
    type file struct{}
    func (file) Close() error { return nil }
    func (file) Error() string { return "" }
    func (file) Write(b []byte) (int, error) { return 0, nil }
    func run() {}
"""
NOT_LINKED = {
    "handed to a function of a module that is not on the machine": "func use() { other.Check(file{}) }",
    "an interface of a module that is not on the machine": "func use(w web.Writer) { w.Write(nil) }",
    "a method expression on an interface written in place": "func use() { f := (interface{ Close() error }).Close; _ = f }",
    "a value of a module that is not on the machine": "func use() { other.New().Close() }",
    "a function value": "func use(handler func()) { handler() }",
}


@pytest.mark.parametrize("name", NOT_LINKED)
def test_what_the_page_says_has_no_link(tmp_path: Path, name: str) -> None:
    graph = link_module(tmp_path, {"a.go": SHOP + f"    {NOT_LINKED[name]}\n"})
    made = [e.target_id for e in graph.added if e.source_id == "a.go:use:Function" and e.type in (EdgeType.CALLS, EdgeType.REFERENCES)]
    assert [target for target in made if target.startswith("a.go:file.") or target == "a.go:run:Function"] == []


def test_a_named_function_value_counts_as_used(tmp_path: Path) -> None:
    graph = link_module(tmp_path, {"a.go": SHOP + "    func use(handler func()) { handler() }\n    func start() { use(run) }\n"})
    assert ("a.go:start:Function", "a.go:run:Function") in {
        (e.source_id, e.target_id) for e in graph.added if e.type == EdgeType.REFERENCES
    }


def test_a_call_on_the_larger_interface_lists_what_fits_the_smaller_one(tmp_path: Path) -> None:
    code = """
        package shop
        type closer interface{ Close() }
        type both interface{ closer; Open() }
        type door struct{}
        func (door) Close() {}
        func use(b both) { b.Close() }
    """
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:use", certain=False) == ["a.go:door.Close"]


def test_the_reasons_why_a_symbol_is_alive(tmp_path: Path) -> None:
    files = {
        "main.go": "package main\nfunc main() {}\nfunc init() {}\n//export hook\nfunc hook() {}\n",
        "lib/lib.go": "package lib\nfunc Open() {}\ntype Cart struct{}\n",
        "lib/lib_test.go": "package lib\nfunc helper() {}\n",
    }
    graph = detect_dead_code(link_module(tmp_path, files), tmp_path)
    reasons = {n.name: str((n.metadata or {}).get("alive_reason")).split(":")[0] for n in graph.iter_nodes() if n.kind != "File"}
    expected = {
        "main": "alive_entry",
        "init": "alive_entry",
        "hook": "alive_exported",
        "Open": "alive_public_api",
        "Cart": "alive_public_api",
    }
    assert reasons == {**expected, "helper": "alive_test"}
