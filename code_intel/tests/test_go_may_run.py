"""A Go call through an interface: one link to the interface's method, which each method that fits implements."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")

NAMED = "type sink interface{ Write(b []byte) (int, error) }\n"
ASKED = {
    "named": ("", NAMED, "sink"),
    "in place": ("", "", "interface{ Write(b []byte) (int, error) }"),
    "outside": ('import "io"\n', "", "io.Writer"),
    "outside, embedded": ('import "io"\n', "type sink interface{ io.Writer; Name() }\n", "sink"),
    "outside, embedded in place": ('import "io"\n', "", "interface{ io.Writer; Name() }"),
    "a type parameter": ("", NAMED, "sink"),
    "a type parameter, outside": ('import "io"\n', "", "io.Writer"),
}


def _module(asked: str, calls: int, types: int) -> dict[str, str]:
    imports, declared, written = ASKED[asked]
    param = "func use{i}[T {t}](w T)" if asked.startswith("a type parameter") else "func use{i}(w {t})"
    uses = "".join(param.format(i=i, t=written) + " { w.Write(nil) }\n" for i in range(calls))
    wraps = "struct{ io.Writer }" if "outside" in asked else "struct{}"
    made = "".join(
        f"type T{i} {wraps}\nfunc (*T{i}) Write(b []byte) (int, error) {{ return 0, nil }}\nfunc (*T{i}) Name() {{}}\n"
        for i in range(types)
    )
    return {"a.go": f"package app\n{imports}{declared}{uses}", "b.go": f"package app\n{imports}{made}"}


@pytest.mark.parametrize("asked", ASKED)
def test_links_grow_with_calls_and_types_not_with_their_product(tmp_path: Path, asked: str) -> None:
    def stored(calls: int, types: int) -> int:
        root = tmp_path / f"{calls}-{types}"
        root.mkdir()
        graph = link_module(root, _module(asked, calls, types))
        for i in range(calls):
            assert graph.calls(f"a.go:use{i}", certain=False) == [f"b.go:T{t}.Write" for t in range(types)]
            assert len(graph.calls(f"a.go:use{i}")) == 1
        return len(graph.added) + sum(len((n.metadata or {}).get("dead_code_refs", ())) for n in graph.iter_nodes())

    one, more_calls, more_types, both = stored(5, 5), stored(25, 5), stored(5, 25), stored(25, 25)
    assert both - one == (more_calls - one) + (more_types - one)


def test_a_method_from_outside_has_a_node_that_is_no_code_of_the_module(tmp_path: Path) -> None:
    graph = link_module(tmp_path, _module("outside", 1, 1))
    (called,) = graph.calls("a.go:use0")
    node = graph.get_node(f"{called}:ExternalModule")
    assert called == "<external>:io.Writer.Write" and node is not None
    assert node.file_path == "<external>" and node.metadata == {"language": "go", "dispatches": node.id}


def test_a_method_from_outside_that_no_type_here_has_gets_no_node(tmp_path: Path) -> None:
    graph = link_module(tmp_path, _module("outside", 1, 0))
    assert graph.calls("a.go:use0") == [] and not [n for n in graph.iter_nodes() if "Writer" in n.id]


@pytest.mark.parametrize(
    "written, package, method", [("os.File", "os", "Sync()"), ("exec.Cmd", "os/exec", "Run()"), ("http.Header", "net/http", 'Get("")')]
)
def test_a_type_that_is_no_interface_never_runs_the_method_of_a_type_that_embeds_it(
    tmp_path: Path, written: str, package: str, method: str
) -> None:
    name = method.partition("(")[0]
    code = f'package app\nimport "{package}"\ntype own struct{{ *{written} }}\nfunc (own) {name}() {{}}\nfunc use(x *{written}, y own) {{ x.{method}; y.{name}() }}\n'
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:use") == [f"a.go:own.{name}"]
    assert graph.calls("a.go:use", certain=False) == []


def test_a_type_of_an_unknown_module_may_be_an_interface(tmp_path: Path) -> None:
    code = 'package app\nimport "example.com/web"\ntype own struct{ web.Writer }\nfunc (own) Flush() {}\nfunc use(x web.Writer) { x.Flush() }\n'
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:use", certain=False) == ["a.go:own.Flush"]


def test_each_build_s_method_fits(tmp_path: Path) -> None:
    files = {
        "a.go": "package app\ntype device interface{ Up() }\nfunc use(d device) { d.Up() }\n",
        "t_linux.go": "package app\ntype tun struct{}\nfunc (tun) Up() {}\n",
        "t_windows.go": "package app\ntype tun struct{ n int }\nfunc (tun) Up() {}\n",
    }
    assert sorted(link_module(tmp_path, files).calls("a.go:use", certain=False)) == ["t_linux.go:tun.Up", "t_windows.go:tun.Up"]


@pytest.mark.parametrize("package, interface", [("net/http", "http.ResponseWriter"), ("example.com/web", "web.Writer")])
def test_a_struct_runs_the_method_of_the_outside_interface_it_embeds(tmp_path: Path, package: str, interface: str) -> None:
    code = f"""
        package app
        import "{package}"
        type wrap struct{{ {interface} }}
        type last struct{{ {interface} }}
        func (last) WriteHeader(code int) {{}}
        func use(w *wrap) {{ w.WriteHeader(200) }}
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:use", certain=False) == ["a.go:last.WriteHeader"]


def test_a_field_that_holds_a_function_runs_no_method_of_its_name(tmp_path: Path) -> None:
    code = "package app\ntype proof struct{ Eval func() }\ntype sum struct{ proof }\nfunc (sum) Eval() {}\nfunc use(p proof) { p.Eval() }\n"
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:use") == [] and graph.calls("a.go:use", certain=False) == []


def test_a_method_that_one_build_promotes_fits(tmp_path: Path) -> None:
    files = {
        "a.go": 'package app\nimport "io"\nfunc use(c io.Closer) { c.Close() }\ntype file struct{}\nfunc (*file) Close() error { return nil }\n',
        "t_linux.go": "package app\ntype tun struct{ *file }\n",
        "t_windows.go": 'package app\nimport "io"\ntype tun struct{ io.Closer }\nfunc (tun) Close() error { return nil }\n',
    }
    assert sorted(link_module(tmp_path, files).calls("a.go:use", certain=False)) == ["a.go:file.Close", "t_windows.go:tun.Close"]


def test_a_type_that_is_another_outside_interface_in_each_build(tmp_path: Path) -> None:
    files = {
        "a.go": "package app\nfunc use(s stream) { s.Close() }\n",
        "s_linux.go": 'package app\nimport "io"\ntype stream = io.ReadCloser\n',
        "s_windows.go": 'package app\nimport "io"\ntype stream = io.WriteCloser\n',
        "t.go": 'package app\nimport "io"\ntype in struct{ io.ReadCloser }\nfunc (in) Close() error { return nil }\n',
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("a.go:use", certain=False) == ["<external>:io.ReadCloser.Close", "t.go:in.Close"]


def test_places_and_builds_that_ask_for_the_same_method_link_to_the_one_that_types_implement(tmp_path: Path) -> None:
    files = {
        "a.go": "package app\nfunc f(x interface{ Up() }) { x.Up() }\nfunc g(x interface{ Up() }) { x.Up() }\nfunc h(d device) { d.Up() }\n",
        "d_linux.go": "package app\ntype device interface{ Up() }\n",
        "d_windows.go": "package app\ntype device interface{ Up(); Down() }\n",
        "t.go": "package app\ntype tun struct{}\nfunc (tun) Up() {}\nfunc (tun) Down() {}\n",
    }
    graph = link_module(tmp_path, files)
    for user in "fgh":
        assert graph.calls(f"a.go:{user}", certain=False).count("t.go:tun.Up") == 1
    to = [(e.source_id, e.target_id) for e in graph.added if e.type == EdgeType.IMPLEMENTS and e.source_id.endswith(f":{NodeKind.METHOD}")]
    marked = {n.id: graph.dispatches(n.id) for n in graph.iter_nodes() if graph.dispatches(n.id)}
    assert {(source, target) for source, target in to if source in marked} == {(m, by) for m, by in marked.items() if m != by}
    assert len(marked) == 5 and {source for source, _target in to if source not in marked} == {"t.go:tun.Up:Method", "t.go:tun.Down:Method"}


@pytest.mark.parametrize("outside, made", [("io.Writer", True), ("time.Duration", False), ("bytes.Buffer", False), ("x.Conn", True)])
def test_a_node_only_for_a_type_that_can_be_an_interface(tmp_path: Path, outside: str, made: bool) -> None:
    code = f"""
        package app
        import ("bytes"; "io"; "time"; "example.com/x")
        type wraps struct{{ {outside} }}
        func (wraps) Write(p []byte) (int, error) {{ return 0, nil }}
        func use(v {outside}) {{ v.Write(nil) }}
        var _ = []any{{bytes.NewReader, io.EOF, time.Now, x.New}}
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert (any(n.id.endswith(f"{outside}.Write:ExternalModule") for n in graph.iter_nodes())) is made


@pytest.mark.parametrize(
    "linux, windows",
    [
        ("interface{ interface{ Close() } }", "interface{ interface{ Close() }; Name() string }"),
        ("interface{ interface{ Close() } }", "interface{ Close() }"),
        ("interface{ Close() }", "interface{ interface{ interface{ Close() } } }"),
    ],
)
def test_a_method_that_stands_in_a_nested_interface_of_one_build(tmp_path: Path, linux: str, windows: str) -> None:
    files = {
        "a.go": 'package app\ntype box struct{}\nfunc (box) Close() {}\nfunc (box) Name() string { return "" }\nfunc use(x T) { x.Close() }\n',
        "t_linux.go": f"package app\ntype T {linux}\nfunc here(x T) {{ x.Close() }}\n",
        "t_windows.go": f"package app\ntype T {windows}\nfunc there(x T) {{ x.Close() }}\n",
    }
    graph = link_module(tmp_path, files)
    for build, caller in (("t_linux.go", "here"), ("t_windows.go", "there")):
        assert graph.calls(f"{build}:{caller}", certain=False) == ["a.go:box.Close"]
        assert [c.partition(":")[0] for c in graph.calls(f"{build}:{caller}")] == [build]
    *asked, fits = sorted(graph.calls("a.go:use", certain=False), key=lambda c: c.startswith("a.go"))
    assert fits == "a.go:box.Close" and [c.partition(":")[0] for c in sorted(asked)] == ["t_linux.go", "t_windows.go"]


def test_a_generic_interface_that_nests_in_one_build(tmp_path: Path) -> None:
    files = {
        "a.go": "package app\ntype box struct{}\nfunc (box) Get() int { return 1 }\nfunc use(x T[int]) { x.Get() }\n",
        "t_linux.go": "package app\ntype T[P any] interface{ Get() P }\n",
        "t_windows.go": "package app\ntype T[P any] interface{ interface{ Get() P } }\n",
    }
    assert "a.go:box.Get" in link_module(tmp_path, files).calls("a.go:use", certain=False)


SCRIPT = "//go:build ignore\n\npackage main\ntype plan struct{}\n%s\nfunc main() { plan{}.Price() }\n"
FITS = "type order struct{}\ntype tariff interface{ Price(o order) int; Tax() int }\nfunc bill(t tariff) { t.Price(order{}); t.Tax() }\n"
LOCAL = (
    "type local struct{}\nfunc (local) Price(o order) int { return 1 }\nfunc (local) Tax() int { return 2 }\ntype plan struct{ local }\n"
)


@pytest.mark.parametrize(
    "script",
    [
        "func (plan) Price() int { return 44 }\nfunc (plan) Tax() int { return 1 }",  # another signature
        "type order struct{}\nfunc (plan) Price(o ...order) int { return 44 }",  # and one of the two methods
    ],
)
def test_a_method_of_a_script_runs_only_where_its_own_build_fits(tmp_path: Path, script: str) -> None:
    code = f"package main\n{FITS}{LOCAL}func main() {{ bill(plan{{}}) }}\n"
    graph = link_module(tmp_path, {"main.go": code, "gen.go": SCRIPT % script, "export.go": SCRIPT % script})
    assert graph.calls("main.go:bill", certain=False) == ["main.go:local.Price", "main.go:local.Tax"]
    assert not [e for e in graph.added if e.type == EdgeType.IMPLEMENTS and e.source_id.startswith(("gen.go", "export.go"))]


def test_a_type_fits_only_with_every_method_in_one_build(tmp_path: Path) -> None:
    """On windows `tun` has no Down; what it has nearer there hides the Up of `base`, which only linux means."""
    files = {
        "a.go": "package app\ntype device interface{ Up(); Down() }\nfunc use(d device) { d.Up() }\ntype base struct{}\nfunc (base) Up() {}\n",
        "t.go": "package app\ntype tun struct{ base }\n",
        "t_linux.go": "package app\nfunc (tun) Down() {}\n",
        "t_windows.go": "package app\nfunc (tun) Up() {}\n",
    }
    assert link_module(tmp_path, files).calls("a.go:use", certain=False) == ["a.go:base.Up"]
    files["t_linux.go"], files["t_windows.go"] = "package app\n", "package app\nfunc (tun) Up() {}\nfunc (tun) Down() {}\n"
    assert link_module(tmp_path, files).calls("a.go:use", certain=False) == ["t_windows.go:tun.Up"]


def test_a_method_with_another_signature_is_none_of_the_outside_interface(tmp_path: Path) -> None:
    files = {
        "a.go": 'package app\nimport "io"\nfunc use(c io.Closer) { c.Close() }\n',
        "t_linux.go": 'package app\nimport "io"\ntype tun struct{ io.Closer }\nfunc (tun) Close() error { return nil }\n',
        "t_windows.go": "package app\ntype tun struct{}\nfunc (tun) Close(now bool) {}\n",
    }
    assert link_module(tmp_path, files).calls("a.go:use", certain=False) == ["t_linux.go:tun.Close"]


def test_a_call_of_what_an_embedded_unknown_interface_asks_for(tmp_path: Path) -> None:
    code = """
        package app
        import "example.com/web"
        func use(w interface{ web.Writer; Name() }) { w.Write(nil) }
        type log struct{}
        func (log) Name() {}
        func (log) Write(b []byte) (int, error) { return 0, nil }
        type unnamed struct{}
        func (unnamed) Write(b []byte) (int, error) { return 0, nil }
    """
    assert "a.go:log.Write" in link_module(tmp_path, {"a.go": code}).calls("a.go:use", certain=False)
    assert "a.go:unnamed.Write" not in link_module(tmp_path, {"a.go": code}).calls("a.go:use", certain=False)
