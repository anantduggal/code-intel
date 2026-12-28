"""Blank declarations are compile-time code without a name that a use can resolve to."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.go_fixture import link_module
from code_intel.tests.graph_fixture import write_repo
from pipeline.dead_code import detect_dead_code

GO = """\
package main

type T struct{}
type private struct{}
type _ struct{ checked private }
type _ interface{ Check(private) }
type _ = private
func helper() int { return 1 }
func onlyInBlankMethod() {}
func (T) _() { onlyInBlankMethod() }
func _() { _ = original }
const original = 0

func main() {
    m := map[string]int{}
    _, ok := m["a"]
    for _, v := range m { _ = v }
    _ = helper()
    _ = ok
}
"""
RUST = """\
const _: () = assert!(true);
pub fn run() { let _ = 1; }
"""
GO_BLANK = (
    "main.go:_:Function",
    "main.go:T._:Method",
    "main.go:_:Class",
    "main.go:_:Interface",
    "main.go:_:TypeAlias",
)


def _status_of(graph: KnowledgeGraph, symbol: str) -> str | None:
    node = graph.get_node(symbol)
    assert node is not None, symbol
    return (node.metadata or {}).get("dead_status")


def test_blank_go_declarations_keep_compile_time_uses(tmp_path: Path) -> None:
    graph = link_module(tmp_path, {"main.go": GO})
    assert all(graph.get_node(symbol) is not None for symbol in GO_BLANK)
    assert not [
        edge
        for edge in graph.added
        if edge.target_id in GO_BLANK and edge.type in (EdgeType.CALLS, EdgeType.REFERENCES, EdgeType.USES_TYPE)
    ]
    assert graph.calls("main.go:main") == ["main.go:helper"]
    assert graph.calls("main.go:T._") == ["main.go:onlyInBlankMethod"]
    assert any(edge.source_id == GO_BLANK[0] and edge.target_id == "main.go:original:Constant" for edge in graph.added)
    assert all(
        any(edge.source_id == symbol and edge.target_id == "main.go:private:Class" for edge in graph.added) for symbol in GO_BLANK[2:]
    )
    detect_dead_code(graph, tmp_path)
    for symbol in (*GO_BLANK, "main.go:onlyInBlankMethod:Function", "main.go:private:Class"):
        assert _status_of(graph, symbol) not in {"dead", "suspected"}, symbol


@pytest.fixture(scope="module")
def blank_project(tmp_path_factory):
    root = tmp_path_factory.mktemp("blank-names")
    repo = write_repo(
        root,
        {
            "go.mod": "module example.invalid/blanks\n\ngo 1.22\n",
            "main.go": GO,
            "Cargo.toml": '[package]\nname = "blank"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": RUST,
            "labels.py": "def _():\n    return 'label'\n\ndef name():\n    return _()\n",
        },
    )
    db = repo / ".code-intel" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    return repo, db


@pytest.mark.parametrize("command", ["callers", "impact", "sites"])
@pytest.mark.parametrize("symbol", [*GO_BLANK, "src/lib.rs:_:Constant"])
def test_blank_names_have_no_textual_uses_in_answers(blank_project, command, symbol):
    repo, db = blank_project
    answer = CliRunner().invoke(cli, [command, symbol, "--repo", str(repo), "--db", str(db)])
    assert answer.exit_code == 0, answer.output
    assert "No symbol found" not in answer.output
    assert "a text search finds no more" not in answer.output
    assert "lines to decide by reading" not in answer.output
    for text in ("_, ok :=", "for _, v", "let _ =", "main.go: 1", "labels.py: 5"):
        assert text not in answer.output


@pytest.mark.parametrize("command", ["callers", "impact", "sites"])
def test_python_underscore_is_an_ordinary_callable_name(blank_project, command):
    repo, db = blank_project
    answer = CliRunner().invoke(cli, [command, "labels.py:_:Function", "--repo", str(repo), "--db", str(db)])
    assert answer.exit_code == 0, answer.output
    assert "labels.py:4" in answer.output or "labels.py: 5" in answer.output or "labels.py:5" in answer.output


def test_dead_report_keeps_blank_declarations_and_their_dependencies(blank_project):
    repo, db = blank_project
    answer = CliRunner().invoke(cli, ["dead", "--repo", str(repo), "--db", str(db), "--language", "go", "--possibly"])
    assert answer.exit_code == 0, answer.output
    assert "onlyInBlankMethod" not in answer.output
    assert "main.go:11" not in answer.output


def test_blank_local_types_keep_uses_even_in_an_unused_function(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "main.go": """
                package main
                type aliasTarget struct{}
                type fieldTarget struct{}
                func dormant() {
                    type _ = aliasTarget
                    type _ struct{ field fieldTarget }
                }
                func main() {}
            """
        },
    )
    assert {(edge.source_id, edge.target_id) for edge in graph.added if edge.type == EdgeType.USES_TYPE} >= {
        ("main.go:_:TypeAlias", "main.go:aliasTarget:Class"),
        ("main.go:_:Class", "main.go:fieldTarget:Class"),
    }
    detect_dead_code(graph, tmp_path)
    assert _status_of(graph, "main.go:dormant:Function") == "dead"
    for name in ("aliasTarget", "fieldTarget"):
        assert _status_of(graph, f"main.go:{name}:Class") == "alive"
