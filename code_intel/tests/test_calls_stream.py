"""Resolve one file at a time without changing dependency or dispatch semantics."""

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_pairs
from pipeline.call_tracer import trace_calls
from pipeline.symbol_table import SymbolTable


def test_changed_file_that_lost_its_last_call_forgets_its_type_sources(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"a.py": "def first(): return 1\n", "b.py": "def second(): return 2\n"},
        dead_code=False,
    )
    for name in ("a.py", "b.py"):
        graph.set_type_sources(name, {"types.py"})
    trace_calls(graph, SymbolTable(), tmp_path, changed_files={"a.py"})
    assert graph.files_typed_by({"types.py"}) == {"b.py"}


def test_early_callers_can_still_resolve_later_files(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "a.py": "from b import second\n\ndef first(): return second()\n",
            "b.py": "from a import first\n\ndef second(): return first()\n",
        },
        dead_code=False,
    )
    first, second = "a.py:first:Function", "b.py:second:Function"
    assert {(first, second), (second, first)} <= set(call_pairs(graph))
