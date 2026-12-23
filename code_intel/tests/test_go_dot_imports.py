"""A Go dot import: its names hold in its own file, for types, functions and variables alike."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")


def _references(graph) -> list[tuple[str, str]]:
    return [(e.source_id.rsplit(":", 1)[0], e.target_id.rsplit(":", 1)[0]) for e in graph.added if e.type == EdgeType.REFERENCES]


CART = "type Cart struct{}\nfunc (*Cart) Save() {}\n"


def test_a_dot_import_holds_for_its_own_file(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "one/one.go": f"package one\n{CART}",
            "two/two.go": f"package two\n{CART}",
            "a.go": 'package main\nimport . "shop/one"\nfunc f(c *Cart) { c.Save() }\n',
            "b.go": 'package main\nimport . "shop/two"\nfunc g(c *Cart) { c.Save() }\n',
        },
    )
    assert (graph.calls("a.go:f"), graph.calls("b.go:g")) == (["one/one.go:Cart.Save"], ["two/two.go:Cart.Save"])


def test_a_dot_import_gives_what_the_package_declares_not_what_it_imports(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "c/c.go": f"package c\n{CART}",
            "d/d.go": f"package d\n{CART}",
            "b/b.go": 'package b\nimport . "shop/c"\ntype Bin struct{ C *Cart }\n',
            "z.go": 'package main\nimport . "shop/b"\nimport . "shop/d"\nfunc g(c *Cart, b Bin) { c.Save(); b.C.Save() }\n',
        },
    )
    assert graph.calls("z.go:g") == ["d/d.go:Cart.Save", "c/c.go:Cart.Save"]


def test_a_name_from_an_unknown_dot_import_is_not_taken_from_another_file(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": """
                package main
                import . "net/http"
                type P struct{}
                func (*P) ServeHTTP(w ResponseWriter, r *Request) {}
                func f(p *P) { var h Handler = p; _ = h }
            """,
            "b.go": 'package main\nimport . "example.com/web"\nfunc g(p *P) { var h Handler = p; _ = h }\n',
        },
    )
    assert _references(graph) == [("a.go:f", "a.go:P.ServeHTTP")]


@pytest.mark.parametrize("local", ["struct{ Tin }", "struct{ n int }"])
def test_a_type_declared_in_a_function_does_not_hide_a_dot_import_elsewhere(tmp_path: Path, local: str) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": f"package lib\n{CART}",
            "a.go": f"""
                package main
                import . "shop/lib"
                type Tin struct{{}}
                func (Tin) Save() {{}}
                func f() {{ type Cart {local}; var c Cart; _ = c }}
                func g(c *Cart) {{ c.Save() }}
            """,
        },
    )
    assert graph.calls("a.go:g") == ["lib/lib.go:Cart.Save"]


OPEN = "func Open() *Cart { return nil }\n"


def _uses(graph, user: str) -> list[str]:
    return [e.target_id.rsplit(":", 1)[0] for e in graph.added if e.type == EdgeType.USES_TYPE and e.source_id.startswith(f"{user}:")]


@pytest.mark.parametrize("linux", ["a_linux.go", "z_linux.go"])
def test_a_dot_import_comes_before_what_another_build_declares(tmp_path: Path, linux: str) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": f"package lib\n{CART}{OPEN}",
            linux: 'package app\nimport . "shop/lib"\nfunc g(c *Cart) { c.Save(); Open() }\n',
            "b_windows.go": f"package app\n{CART}{OPEN}func h(c *Cart) {{ c.Save(); Open() }}\n",
        },
    )
    assert graph.calls(f"{linux}:g") == ["lib/lib.go:Cart.Save", "lib/lib.go:Open"]
    assert graph.calls("b_windows.go:h") == ["b_windows.go:Cart.Save", "b_windows.go:Open"]
    assert _uses(graph, f"{linux}:g") == ["lib/lib.go:Cart"]


@pytest.mark.parametrize("order", [("one", "two"), ("two", "one")])
def test_what_only_internal_tests_declare_is_not_imported(tmp_path: Path, order: tuple[str, str]) -> None:
    imports = "".join(f'import . "shop/{name}"\n' for name in order)
    graph = link_module(
        tmp_path,
        {
            "one/one.go": "package one\ntype Other struct{}\n",
            "one/one_test.go": f"package one\n{CART}{OPEN}",
            "two/two.go": f"package two\n{CART}{OPEN}",
            "a.go": f"package app\n{imports}var o Other\nfunc g(c *Cart) {{ c.Save(); Open() }}\n",
        },
    )
    assert graph.calls("a.go:g") == ["two/two.go:Cart.Save", "two/two.go:Open"]
    assert _uses(graph, "a.go:g") == ["two/two.go:Cart"]


def test_the_external_tests_of_a_package_see_its_internal_ones(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": "package lib\n",
            "lib/export_test.go": f"package lib\n{CART}",
            "lib/x_test.go": 'package lib_test\nimport . "shop/lib"\nfunc g(c *Cart) { c.Save() }\n',
        },
    )
    assert graph.calls("lib/x_test.go:g") == ["lib/export_test.go:Cart.Save"]


@pytest.mark.parametrize(
    "code, method",
    [
        ("type Cart struct{ Tin }; type Box struct{ c Cart }; var b Box; b.c.Save()", "a.go:Tin.Save"),
        ("type Cart struct{ Tin }; type Box []Cart; var b Box; b[0].Save()", "a.go:Tin.Save"),
        ("type Box struct{ c Cart }; type Cart struct{ Tin }; var b Box; b.c.Save()", "lib/lib.go:Cart.Save"),
        ("{ type Cart struct{ Tin } }; type Box struct{ c Cart }; var b Box; b.c.Save()", "lib/lib.go:Cart.Save"),
    ],
)
def test_a_type_of_a_function_hides_the_import_from_where_it_is_declared(tmp_path: Path, code: str, method: str) -> None:
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": f"package lib\n{CART}",
            "a.go": f'package app\nimport . "shop/lib"\ntype Tin struct{{}}\nfunc (Tin) Save() {{}}\nfunc g() {{ {code} }}\n',
        },
    )
    assert graph.calls("a.go:g") == [method]


def test_a_type_of_a_function_is_not_what_an_unknown_import_brings(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": """
                package app
                import . "example.com/web"
                type Tin struct{}
                func (*Tin) Save() {}
                func f() { type Handler interface{ Save() }; var h Handler; _ = h }
                func g(p *Tin) { var h Handler = p; _ = h }
            """
        },
    )
    assert _references(graph) == []


@pytest.mark.parametrize(
    "interface, method, implements",
    [
        ('import "time"\ntype Putter interface{ Put(c time.Time) }', 'import . "time"\nPut(c Time)', True),
        ('import "example.com/web"\ntype Putter interface{ Put(c web.Thing) }', 'import . "example.com/web"\nPut(c Thing)', True),
        ('import . "example.com/web"\ntype Putter interface{ Put(c Thing) }', 'import . "example.com/other"\nPut(c Thing)', False),
        ('import . "shop/lib"\ntype Putter interface{ Put(c *Cart) }', 'import "shop/lib"\nPut(c *lib.Cart)', True),
        ("type Putter[T any] interface{ Put(c T) }", 'import . "shop/lib"\nPut(c T)', True),
    ],
)
def test_signatures_agree_when_the_imported_types_are_the_same(tmp_path: Path, interface: str, method: str, implements: bool) -> None:
    imported, signature = method.split("\n")
    box = "Box[T any]" if "T)" in signature else "Box"
    graph = link_module(
        tmp_path,
        {
            "lib/lib.go": f"package lib\n{CART}type T struct{{}}\n",
            "k.go": f"package app\n{interface}\n",
            "a.go": f"package app\n{imported}\ntype {box} struct{{}}\nfunc (b {box.replace(' any', '')}) {signature} {{}}\n",
        },
    )
    assert any(e.type == EdgeType.IMPLEMENTS and e.source_id.startswith("a.go:Box:") for e in graph.added) == implements


@pytest.mark.parametrize(
    "lib_file, app_file, home",
    [
        ("//go:build ignore\n\npackage lib\n", "a.go", "a.go"),
        ("//go:build ignore\n\npackage lib\n", "b.go", "b.go"),
        ("//go:build integration\n\npackage lib\n", "b.go", "b.go"),
        ("//go:build windows\n\npackage lib\n", "b.go", "b.go"),
        ("//go:build windows\n\npackage lib\n", "b_linux.go", None),  # which of the two depends on the machine
        ("package lib\n", "b_linux.go", "lib/cart.go"),
    ],
)
def test_the_name_of_the_surer_build_is_meant(tmp_path: Path, lib_file: str, app_file: str, home: str | None) -> None:
    use = 'package app\nimport . "shop/lib"\nfunc g(c *Cart) { c.Save(); Open(); Run() }\n'
    files = {"lib/lib.go": "package lib\nfunc Run() {}\n", "lib/cart.go": f"{lib_file}{CART}{OPEN}", "a.go": use}
    files[app_file] = files.get(app_file, "package app\n") + CART + OPEN
    graph = link_module(tmp_path, files)
    found = graph.calls("a.go:g") + graph.calls("a.go:g", certain=False)
    assert found == ([f"{home}:Cart.Save", f"{home}:Open"] if home else []) + ["lib/lib.go:Run"]


@pytest.mark.parametrize(
    "code, method",
    [
        ("type ( Box struct{ c Cart }; Cart struct{ Tin } ); var b Box; b.c.Save()", "lib/lib.go:Cart.Save"),
        ("type ( Cart struct{ Tin }; Box struct{ c Cart } ); var b Box; b.c.Save()", "a.go:Tin.Save"),
        ("L: type Cart struct{ Tin }; type Box struct{ c Cart }; var b Box; b.c.Save(); goto L", "a.go:Tin.Save"),
        ("type Cart = Tin; type Box struct{ c Cart }; var b Box; b.c.Save()", "a.go:Tin.Save"),
    ],
)
def test_a_type_of_a_function_starts_at_its_own_name(tmp_path: Path, code: str, method: str) -> None:
    """Go spec, "Declarations and scope"."""
    app = f'package app\nimport . "shop/lib"\ntype Tin struct{{}}\nfunc (Tin) Save() {{}}\nfunc g() {{ {code} }}\n'
    graph = link_module(tmp_path, {"lib/lib.go": f"package lib\n{CART}", "a.go": app})
    assert graph.calls("a.go:g") == [method]


@pytest.mark.parametrize(
    "imports, other", [(("web", "z"), ("web",)), (("web", "fmt"), ("web",)), (("web", "z"), ("z", "web")), (("web",), ("z", "web"))]
)
def test_the_same_unknown_type_beside_other_imports(tmp_path: Path, imports: tuple[str, ...], other: tuple[str, ...]) -> None:
    def written(names: tuple[str, ...]) -> str:
        return "".join(f'import . "{n if n == "fmt" else f"example.com/{n}"}"\n' for n in names)

    graph = link_module(
        tmp_path,
        {
            "k.go": f"package app\n{written(other)}type Putter interface{{ Put(c Thing) }}\n",
            "a.go": f"package app\n{written(imports)}type Box struct{{}}\nfunc (Box) Put(c Thing) {{}}\n",
        },
    )
    assert any(e.type == EdgeType.IMPLEMENTS and e.source_id.startswith("a.go:Box:") for e in graph.added)
