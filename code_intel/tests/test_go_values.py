"""Go functions used as values, interfaces without a name, and constants: what they link."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")


def _references(graph) -> list[tuple[str, str, int, float]]:
    return [
        (e.source_id.rsplit(":", 1)[0], e.target_id.rsplit(":", 1)[0], e.metadata["call_line"], e.confidence)
        for e in graph.added
        if e.type == EdgeType.REFERENCES and not e.target_id.endswith(":Constant")  # who reads a variable: test_go_fields.py
    ]


def test_a_function_used_as_a_value_is_referenced_not_called(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": "package lib\ntype Cart struct{}\nfunc (Cart) Save() {}\nfunc Run() {}\n",
            "a.go": """
            package main
            import "shop/lib"
            var table = map[string]func(){"run": lib.Run, "own": own}
            func own() {}
            func use(f func()) { f() }
            func main() {
                use(own)
                own()
                c := lib.Cart{}
                later := c.Save
                every := lib.Cart.Save
                own := func() {}
                use(own)
                _, _ = later, every
            }
        """,
        },
    )
    assert _references(graph) == [
        ("a.go:a.go", "lib/lib.go:Run", 3, 1.0),
        ("a.go:a.go", "a.go:own", 3, 1.0),
        ("a.go:main", "a.go:own", 7, 1.0),
        ("a.go:main", "lib/lib.go:Cart.Save", 10, 0.8),
        ("a.go:main", "lib/lib.go:Cart.Save", 11, 0.8),
    ]
    assert graph.calls("a.go:main") == ["a.go:use", "a.go:own", "a.go:use"]


def test_users_of_a_variable_depend_on_the_function_that_gives_it_its_type(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": "package lib\nfunc Run() {}\nvar Hook = Run\n",
            "a.go": """
            package main
            import "shop/lib"
            var sleep, run = pause, lib.Run
            var typed func() = pause
            var again = sleep
            func pause() {}
            func calls() { sleep(); run(); lib.Hook() }
            func sets() { sleep = nil; typed() }
            func own() { sleep := func() {}; sleep() }
            func twice() { again() }
        """,
        },
    )
    via = [(e.source_id, e.target_id, e.metadata["via_variable"]) for e in graph.added if "via_variable" in (e.metadata or {})]
    pause, run = "a.go:pause:Function", "lib/lib.go:Run:Function"
    assert via == [
        ("a.go:a.go:File", pause, "sleep"),
        ("a.go:calls:Function", pause, "sleep"),
        ("a.go:calls:Function", run, "run"),
        ("a.go:calls:Function", run, "Hook"),
        ("a.go:sets:Function", pause, "sleep"),
        ("a.go:twice:Function", pause, "again"),
    ]
    assert graph.calls("a.go:calls") == []


@pytest.mark.parametrize(
    "code, target",
    [
        ("var sleep = (pause)\nfunc f() { sleep() }", "a.go:pause"),
        ("func wait[T any](t T) {}\nvar sleep = wait[int]\nfunc f() { sleep(1) }", "a.go:wait"),
        ('func wait[T, U any](t T, u U) {}\nvar sleep = wait[int, string]\nfunc f() { sleep(1, "") }', "a.go:wait"),
        ("func f() { Hook() }", "lib/lib.go:Run"),
        ("var sleep = Run\nfunc f() { sleep() }", "lib/lib.go:Run"),
        ("func f() { g := Run; g() }", "lib/lib.go:Run"),
        ("func f(Hook func()) { Hook() }", None),
        ("var list = []func(){pause}\nvar sleep = list[0]\nfunc f() { sleep() }", None),
    ],
)
def test_what_a_variable_holds_is_read_as_the_language_writes_it(tmp_path: Path, code: str, target: str | None) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": "package lib\nfunc Run() {}\nvar Hook = Run\n",
            "a.go": f'package main\nimport . "shop/lib"\nfunc pause() {{}}\n{code}\n',
        },
    )
    assert [to for user, to, _line, _confidence in _references(graph) if user == "a.go:f"] == ([target] if target else [])


def test_a_type_of_a_dot_import_is_known_everywhere_in_the_file(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": "package lib\ntype Cart struct{}\nfunc (*Cart) Save() {}\ntype List[T any] struct{ First T }\n",
            "a.go": """
            package main
            import . "shop/lib"
            type box struct { cart *Cart; all List[*Cart] }
            func open() *Cart { return &Cart{} }
            func main() { open().Save(); var b box; b.cart.Save(); b.all.First.Save() }
        """,
        },
    )
    assert sorted(graph.calls("a.go:main")) == ["a.go:open", *["lib/lib.go:Cart.Save"] * 3]


def test_a_function_called_with_its_type_arguments_is_not_a_value(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": """
        package main
        func put[T any](n int, t T) {}
        func pause() {}
        func main() { put[string](1, ""); (pause)() }
    """
        },
    )
    assert (graph.calls("a.go:main"), _references(graph)) == (["a.go:put", "a.go:pause"], [])


def test_a_value_of_undecided_builds_is_referenced_as_possible(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": "package app\nvar hook = open\n",
            "b_windows.go": "package app\nfunc open() {}\n",
            "c.go": "//go:build !windows\n\npackage app\nfunc open() {}\n",
        },
    )
    assert sorted(_references(graph)) == [("a.go:a.go", "b_windows.go:open", 2, 0.5), ("a.go:a.go", "c.go:open", 2, 0.5)]


CLOSERS = """
    package app
    type File struct{}
    func (*File) Close() *Report { return nil }
    type Other struct{}
    func (*Other) Close(now bool) *Report { return nil }
    type Report struct{}
    func (*Report) Print() {}
    type Named interface { Size() int }
"""


@pytest.mark.parametrize(
    "call",
    [
        "func f(x any) { if c, ok := x.(interface{ Close() *Report }); ok { c.Close().Print() } }",
        "func f(x interface{ Close() *Report }) { x.Close().Print() }",
        "func f[T interface{ Close() *Report }](x T) { x.Close().Print() }",
        "type box struct{ c interface{ Close() *Report } }\nfunc f(b box) { b.c.Close().Print() }",
        'var open = map[string]interface{ Close() *Report }{}\nfunc f() { open["a"].Close().Print() }',
    ],
)
def test_a_call_through_an_unnamed_interface_may_run_the_method_of_each_type_that_has_its_methods(tmp_path: Path, call: str) -> None:
    graph = link_module(tmp_path, {"a.go": CLOSERS, "f.go": f"package app\n{call}\n"})
    asked, printed = sorted(graph.calls("f.go:f"), reverse=True)
    assert asked.startswith("f.go:interface#") and asked.endswith(".Close") and printed == "a.go:Report.Print"
    assert graph.calls("f.go:f", certain=False) == ["a.go:File.Close"]


def test_an_unnamed_interface_has_the_methods_of_those_it_embeds(tmp_path: Path) -> None:
    source = "package app\nfunc f(x interface{ Named; Close() *Report }) { x.Size(); x.Close() }\n"
    more = "package app\ntype Both struct{}\nfunc (Both) Size() int { return 0 }\nfunc (Both) Close() *Report { return nil }\n"
    graph = link_module(tmp_path, {"a.go": CLOSERS, "f.go": source, "more.go": more})
    assert graph.calls("f.go:f") == ["a.go:Named.Size", "f.go:interface#f-1.Close"]
    assert graph.calls("f.go:f", certain=False) == ["more.go:Both.Size", "more.go:Both.Close"]


def test_a_constant_has_the_type_written_or_repeated_from_the_line_above(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": 'package lib\ntype State int\nfunc (State) Name() string { return "" }\nconst (\n\tOff State = iota\n\tOn\n\n\tMade = State(7)\n\tAgain\n\tPlain = 3\n\tBare\n)\n',
            "a.go": """
            package app
            import "shop/lib"
            func f() {
                lib.Off.Name()
                lib.On.Name()
                lib.Made.Name()
                lib.Again.Name()
                lib.Bare.Name()
                const (
                    here lib.State = iota
                    there
                )
                there.Name()
                for s := lib.Off; s < lib.On; s++ { s.Name() }
            }
        """,
        },
    )
    assert graph.calls("a.go:f") == ["lib/lib.go:State.Name"] * 6
