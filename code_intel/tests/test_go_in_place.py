"""Go interfaces written in place, `x.(interface{ Close() error })`: each method has a symbol where it is written."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import RecordingGraph, link_module
from pipeline.dead_code import detect_dead_code

pytest.importorskip("tree_sitter_go")


def _methods(graph: RecordingGraph) -> dict[str, int | None]:
    return {n.id.rsplit(":", 1)[0]: n.start_line for n in graph.iter_nodes() if (n.metadata or {}).get("receiver") == "interface"}


@pytest.mark.parametrize(
    "code, line",
    [
        ("func use(x any) {\n x.(interface{ Close() }).Close()\n}", 3),
        ("func use(x any) {\n if c, ok := x.(interface{\n  Close()\n }); ok { c.Close() }\n}", 4),
        ("func use(x any) {\n switch c := x.(type) {\n case interface{ Close() }: c.Close()\n }\n}", 4),
        ("func use(c interface{ Close() }) { c.Close() }", 2),
        ("type box struct{ c interface{ Close() } }\nfunc use(b box) { b.c.Close() }", 2),
        ("type closer = interface{ Close() }\nfunc use(c closer) { c.Close() }", 2),
        ("func use[T interface{ Close() }](t T) { t.Close() }", 2),
        ("var made interface{ Close() }\nfunc use() { made.Close() }", 2),
        ("var made = func() interface{ Close() } { return nil }\nfunc use() { made().Close() }", 2),
        ("var (\n made = build(\n  1, func() interface{ Close() } { return nil })\n)\nfunc build[T any](n int, t T) T { return t }\n"
         "func use() { made().Close() }", 4),
    ],
)  # fmt: skip
def test_a_call_links_to_the_method_where_it_is_written(tmp_path: Path, code: str, line: int) -> None:
    graph = link_module(tmp_path, {"a.go": f"package app\n{code}\n"})
    assert [_methods(graph)[t] for t in graph.calls("a.go:use")] == [line]


def test_an_interface_with_a_name_has_no_second_symbol(tmp_path: Path) -> None:
    graph = link_module(tmp_path, {"a.go": "package app\ntype closer interface{ Close() }\nfunc use(c closer) { c.Close() }\n"})
    assert _methods(graph) == {}
    assert graph.calls("a.go:use") == ["a.go:closer.Close"]


def test_a_method_it_embeds_is_the_embedded_interfaces(tmp_path: Path) -> None:
    code = "package app\ntype closer interface{ Close() }\nfunc use(x any) { v := x.(interface{ closer; Save() }); v.Close(); v.Save() }\n"
    graph = link_module(tmp_path, {"a.go": code})
    assert [t.rsplit(".", 1)[1] for t in graph.calls("a.go:use")] == ["Close", "Save"]
    assert graph.calls("a.go:use")[0] == "a.go:closer.Close"


def _many(calls: int, types: int) -> dict[str, str]:
    uses = "".join(f"func use{i}(x any) {{ x.(interface{{ Validate() error }}).Validate() }}\n" for i in range(calls))
    made = "".join(f"type T{i} struct{{}}\nfunc (*T{i}) Validate() error {{ return nil }}\n" for i in range(types))
    return {"a.go": f"package app\n{uses}", "b.go": f"package app\n{made}"}


def test_links_grow_with_calls_and_types_not_with_their_product(tmp_path: Path) -> None:
    def stored(calls: int, types: int) -> int:
        root = tmp_path / f"{calls}-{types}"
        root.mkdir()
        graph = link_module(root, _many(calls, types))
        kept = sum(len((n.metadata or {}).get("dead_code_refs", ())) for n in graph.iter_nodes())
        return len(graph.added) + kept

    one, more_calls, more_types, both = stored(5, 5), stored(25, 5), stored(5, 25), stored(25, 25)
    assert both - one == (more_calls - one) + (more_types - one)


def test_places_that_ask_for_the_same_reach_the_same_methods(tmp_path: Path) -> None:
    files = _many(3, 2)
    files["c.go"] = """package app
type other struct{}
func (other) Validate() {}
func (*T0) Close() {}
func both(x any) { v := x.(interface{ Validate() error; Close() }); v.Validate(); v.Close() }
"""
    graph = link_module(tmp_path, files)
    for i in range(3):
        assert sorted(graph.calls(f"a.go:use{i}", certain=False)) == ["b.go:T0.Validate", "b.go:T1.Validate"]
    assert sorted(graph.calls("c.go:both", certain=False)) == ["b.go:T0.Validate", "c.go:T0.Close"]


def test_a_method_only_reached_through_one_is_alive(tmp_path: Path) -> None:
    code = """
        package main
        type disk struct{}
        func (disk) flush() { helper() }
        func (disk) spare() {}
        type tape struct{}
        func (tape) flush() {}
        func helper() {}
        func show(x any) { x.(interface{ flush() }).flush() }
        func again(x any) { x.(interface{ flush() }).flush() }
        func value(x any) func() { return x.(interface{ sync() }).sync }
        func (tape) sync() {}
        func unused(x any) { x.(interface{ spare() }).spare() }
        func main() { again(disk{}); show(tape{}); value(tape{})() }
    """
    graph = detect_dead_code(link_module(tmp_path, {"main.go": code}), tmp_path)
    dead = {n.id.split(":")[1] for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")}
    assert dead == {"unused"}  # an interface has no verdict of its own, so what it asks for counts as used: `spare` too


def test_a_type_handed_over_to_one_depends_on_its_method(tmp_path: Path) -> None:
    code = "package app\ntype disk struct{}\nfunc (disk) Close() {}\nfunc take(c interface{ Close() }) {}\nfunc give() { take(disk{}) }\n"
    graph = link_module(tmp_path, {"a.go": code})
    used = {e.target_id.rsplit(":", 1)[0] for e in graph.added if e.type == EdgeType.REFERENCES and e.source_id == "a.go:give:Function"}
    assert used == {"a.go:disk.Close", *_methods(graph)}
