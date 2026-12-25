"""Who asks for the callers of a Go symbol does not get the lines to read where a library has the same name."""

from __future__ import annotations

import asyncio
import textwrap
from pathlib import Path

import pytest
from mcp.types import TextContent

from code_intel.explorer.app import create_mcp_server
from code_intel.tests.differential import Repo, build
from code_intel.tests.go_fixture import link_module
from code_intel.tests.test_go_update import updated
from pipeline.languages.go_of_a_library import NOTES

pytest.importorskip("tree_sitter_go")

CART = """
    package shop
    type Cart struct{ Name string }
    func (c Cart) Header() string { return c.Name }
    """
OPEN, NOT_IT = "no link says what is meant there", "Not it: "


def answer(root: Path, symbol: str, **files: str) -> str:
    """What `callers` says of a symbol of a project with these files."""
    repo = Repo(root / "repo")
    for path, text in {"go.mod": "module shop\n\ngo 1.24\n", **{f"{name}.go": text for name, text in files.items()}}.items():
        repo.write(path, textwrap.dedent(text).lstrip())
    repo.commit("shop")
    db = repo.path / ".code-intel" / "graph.db"
    build(repo.path, db, incremental=False)
    asked = asyncio.run(create_mcp_server(db, repo_path=repo.path).call_tool("callers", {"symbol": symbol}))
    blocks = asked[0] if isinstance(asked, tuple) else asked
    return "".join(block.text for block in blocks if isinstance(block, TextContent))


def open_lines(said: str) -> list[str]:
    """The code of the lines that the reader has to look at."""
    _before, found, after = said.partition(OPEN)
    return [line.partition(" | ")[2] for line in after.partition("\n\n")[0].splitlines() if line.startswith("- ")] if found else []


def not_it(said: str) -> str:
    return next((line.removeprefix(NOT_IT) for line in said.splitlines() if line.startswith(NOT_IT)), "")


def test_a_library_has_the_same_name(tmp_path: Path) -> None:
    use = """
        package shop
        import (
            "net/http"
            "example.net/far"
        )
        func Use(c Cart, req *http.Request, w http.ResponseWriter, f far.Thing) {
            c.Header()
            req.Header.Set("a", "b")
            w.Header().Set("a", "b")
            f.Header()
        }
        """
    said = answer(tmp_path, "Cart.Header", cart=CART, use=use)
    assert "## Callers of Cart.Header [cart.go:3]: 1" in said
    assert open_lines(said) == ["f.Header()"]  # nothing is known of that type
    assert not_it(said).startswith("2 lines with another symbol of that name (")
    assert "net/http.Request.Header 1" in not_it(said)
    assert "net/http.ResponseWriter.Header 1" in not_it(said)


def test_a_line_with_two_of_them_is_not_settled_by_one(tmp_path: Path) -> None:
    use = """
        package shop
        import (
            "net/http"
            "example.net/far"
        )
        func Use(req *http.Request, f far.Thing) {
            req.Header.Set("a", f.Header())
            req.Header.Set("a", req.Header.Get("b"))
        }
        """
    said = answer(tmp_path, "Cart.Header", cart=CART, use=use)
    assert open_lines(said) == ['req.Header.Set("a", f.Header())']
    assert not_it(said).startswith("1 line with another symbol of that name (net/http.Request.Header 1)")


WRITER = """
    package shop
    import "net/http"
    type Page struct{}
    func (Page) Header() http.Header { return nil }
    func (Page) Write(b []byte) (int, error) { return 0, nil }
    func (Page) WriteHeader(code int) {}
    func Use(w http.ResponseWriter) { w.Header() }
    """


def test_a_librarys_interface_can_run_the_method_of_a_type_that_fits(tmp_path: Path) -> None:
    said = answer(tmp_path, "Page.Header", page=WRITER, cart=CART)
    assert "w.Header()" in "".join(open_lines(said)) and "ResponseWriter.Header" not in not_it(said)


def test_but_not_that_of_a_type_that_does_not(tmp_path: Path) -> None:
    said = answer(tmp_path, "Cart.Header", page=WRITER, cart=CART)
    assert open_lines(said) == [] and "net/http.ResponseWriter.Header 1" in not_it(said)


BODY = """
    package shop
    import (
        "io"
        "net/http"
    )
    func GetBody() (io.ReadCloser, error) { return nil, nil }
    func Use(req *http.Request) {
        %s
        req.GetBody()
    }
    """


@pytest.mark.parametrize(("line", "is_open"), [("req.GetBody = GetBody", True), ("GetBody()", False)])
def test_a_librarys_field_can_hold_a_function_that_is_handed_on(tmp_path: Path, line: str, is_open: bool) -> None:
    said = answer(tmp_path, "GetBody", body=BODY % line)
    assert ("req.GetBody()" in open_lines(said)) == is_open
    assert ("net/http.Request.GetBody 1" in not_it(said)) != is_open


@pytest.mark.parametrize(("line", "is_open"), [("flag.Usage = Usage", True), ("Usage()", False)])
def test_so_can_a_variable_of_its_package(tmp_path: Path, line: str, is_open: bool) -> None:
    use = 'package shop\nimport "flag"\nfunc Usage() {}\nfunc Use() {\n    %s\n    flag.Usage()\n}\n'
    said = answer(tmp_path, "Usage", use=use % line)
    assert ("flag.Usage()" in open_lines(said)) == is_open and ("flag.Usage 1" in not_it(said)) != is_open


CLOSER = """
    package shop
    import "io"
    type closer struct{}
    func (closer) %s { panic("") }
    type shut interface{ Close() error }
    type named struct{ io.Reader; io.Closer }
    type ours struct{ io.Reader; shut }
    func Run(rc io.ReadCloser, p []byte) {
        rc.Close()
        rc.Read(p)
    }
    """


@pytest.mark.parametrize(
    ("value", "method"),
    [
        ("struct{ io.Reader; closer }{r, closer{}}", "Close() error"),
        ("&struct{ io.Reader; *closer }{r, &closer{}}", "Close() error"),
        ("named{r, closer{}}", "Close() error"),
        ("ours{r, closer{}}", "Close() error"),
        ("io.NopCloser(closer{})", "Read(p []byte) (int, error)"),  # the struct is the library's own
    ],
    ids=["in place", "in place, by a pointer", "of two library interfaces", "with one of the project", "made by the library"],
)
def test_a_struct_around_it_has_the_other_methods(tmp_path: Path, value: str, method: str) -> None:
    """`closer` alone is no `io.ReadCloser`, and its method runs all the same."""
    name = method.partition("(")[0]
    use = f'package shop\nimport "io"\nfunc Use(r io.Reader) {{ Run({value}, nil) }}\n'
    said = answer(tmp_path, f"closer.{name}", closer=CLOSER % method, use=use)
    assert any(f"rc.{name}(" in line for line in open_lines(said)) and "io.ReadCloser" not in not_it(said)


def test_a_signature_that_is_not_known_whole_can_be_the_one(tmp_path: Path) -> None:
    """Neither `go-a` nor `go-b` is on this machine, so nothing says which of them is called `alpha`."""
    files = {
        "vendor/modules.txt": "# example.net/lib v1.0.0\n## explicit\nexample.net/lib\n",
        "vendor/example.net/lib/lib.go": 'package lib\nimport alpha "example.net/go-a"\ntype Doer interface{ Do(x alpha.T); Rest() }\n',
        "mine.go": 'package shop\nimport (\n"example.net/go-a"\n"example.net/go-b"\n)\ntype Mine struct{}\nfunc (Mine) Do(x alpha.T) {}\nvar _ beta.T\n',
        "other.go": "package shop\ntype Other struct{}\nfunc (Other) Do(n int) {}\n",
        "use.go": 'package shop\nimport "example.net/lib"\nfunc Use(d lib.Doer) { d.Do(nil) }\n',
    }
    graph = link_module(tmp_path, files, needs="require example.net/lib v1.0.0")
    node = graph.get_node("use.go:use.go:File")
    assert node is not None and (node.metadata or {}).get(NOTES) == {
        "Do": [["example.net/lib.Doer.Do", "interface", [[3, 25]], ["mine.go:Mine.Do:Method"]]]
    }


@pytest.mark.parametrize("is_named", [True, False])
def test_a_package_that_is_not_found_is_a_librarys_only_where_a_go_mod_names_it(tmp_path: Path, is_named: bool) -> None:
    """In a folder of a GOPATH the path of an own package leads nowhere, and so does that of code which is still to be generated."""
    use = 'package shop\nimport "example.net/shop/cart"\nfunc Use() { cart.Header() }\n'
    needs = "require example.net/shop v1.0.0" if is_named else ""
    graph = link_module(tmp_path, {"cart/cart.go": "package cart\nfunc Header() {}\n", "use.go": use}, needs=needs)
    node = graph.get_node("use.go:use.go:File")
    found = (node.metadata or {}).get(NOTES, {}) if node is not None else None
    assert found == ({"Header": [["example.net/shop/cart.Header", "holder", [[3, 18]]]]} if is_named else {})


def test_a_variable_that_holds_an_error_can_hold_no_function(tmp_path: Path) -> None:
    """`tar.ErrHeader` is made by `errors.New`, in another package: that somebody hands on the project's own changes nothing there."""
    use = """
        package shop
        import "archive/tar"
        var ErrHeader = tar.ErrHeader
        func Mine() error { return ErrHeader }
        func Theirs() error { return tar.ErrHeader }
        """
    said = answer(tmp_path, "ErrHeader", use=use)
    assert "archive/tar.ErrHeader" in not_it(said) and "func Theirs() error { return tar.ErrHeader }" not in open_lines(said)


def test_a_type_that_embeds_the_librarys_interface_fits_it(tmp_path: Path) -> None:
    page = """
        package shop
        import "net/http"
        type Page struct{ http.ResponseWriter }
        func (p Page) Header() http.Header { return p.ResponseWriter.Header() }
        func Use(w http.ResponseWriter) { w.Header() }
        """
    said = answer(tmp_path, "Page.Header", page=page, cart=CART)
    assert "w.Header()" in said and "net/http.ResponseWriter.Header" not in not_it(said)


def test_a_librarys_struct_has_the_method_from_an_interface_that_it_embeds(tmp_path: Path) -> None:
    """`ssh.ServerConn` has `Close` from `ssh.Conn`, which a type of the project can fit."""
    files = {
        "go.mod": "module shop\n\ngo 1.24\n\nrequire example.net/far v1.0.0\n",
        "vendor/modules.txt": "# example.net/far v1.0.0\n## explicit\nexample.net/far\n",
        "vendor/example.net/far/far.go": "package far\ntype Conn interface{ Shut() error }\ntype Server struct{ Conn }\ntype Plain struct{}\nfunc (Plain) Shut() error { return nil }\n",
        "use.go": """package shop
import "example.net/far"
type Mine struct{}
func (Mine) Shut() error { return nil }
func Use(s far.Server, p far.Plain) { s.Shut(); p.Shut() }
""",
    }
    graph = link_module(tmp_path, files)
    node = graph.get_node("use.go:use.go:File")
    assert node is not None and (node.metadata or {}).get(NOTES) == {
        "Shut": [
            ["example.net/far.Conn.Shut", "interface", [[5, 40]], ["use.go:Mine.Shut:Method"]],
            ["example.net/far.Plain.Shut", "fixed", [[5, 50]]],
        ]
    }


def test_only_what_can_hold_a_function_can_run_one(tmp_path: Path) -> None:
    """`Request.Header` is a map: that somebody hands on `Cart.Header` changes nothing there."""
    use = """
        package shop
        import "net/http"
        func each(f func() string) {}
        func Use(c Cart, req *http.Request) {
            each(c.Header)
            req.Header.Set("a", "b")
        }
        """
    said = answer(tmp_path, "Cart.Header", cart=CART, use=use)
    assert open_lines(said) == [] and "net/http.Request.Header 1" in not_it(said)


def test_a_type_of_the_project_has_it_from_a_library(tmp_path: Path) -> None:
    use = """
        package shop
        import "net/http"
        type Writer interface{ http.ResponseWriter; Size() int }
        type Ask struct{ *http.Request; Host int }
        func Use(w Writer, a Ask) { w.Header(); _ = a.Header; _ = a.Host }
        """
    assert notes(tmp_path, use) == {
        "Header": [["net/http.Request.Header", "fixed", [[5, 46]]], ["net/http.ResponseWriter.Header", "interface", [[5, 30]]]],
        "Request": [["net/http.Request", "fixed", [[4, 23]]]],
    }


def test_a_type_of_a_test_can_fit_as_well(tmp_path: Path) -> None:
    test = "package shop\ntype fake struct{}\nfunc (fake) Close() error { return nil }\n"
    use = 'package shop\nimport "io"\nfunc Use(c io.Closer) { c.Close() }\n'
    graph = link_module(tmp_path, {"use.go": use, "use_test.go": test})
    node = graph.get_node("use.go:use.go:File")
    assert node is not None and (node.metadata or {}).get(NOTES) == {
        "Close": [["io.Closer.Close", "interface", [[3, 26]], ["use_test.go:fake.Close:Method"]]]
    }


def test_a_struct_that_embeds_an_interface_of_the_project_fits_with_its_methods(tmp_path: Path) -> None:
    use = 'package shop\nimport "io"\ntype Port interface{ Close() error }\ntype stub struct{ Port }\nfunc Use(c io.Closer) { c.Close() }\n'
    graph = link_module(tmp_path, {"use.go": use})
    node = graph.get_node("use.go:use.go:File")
    assert node is not None and (node.metadata or {}).get(NOTES) == {
        "Close": [["io.Closer.Close", "interface", [[5, 26]], ["use.go:Port.Close:Method"]]]
    }


def test_two_symbols_that_are_asked_for_at_once(tmp_path: Path) -> None:
    """The library's interface can run one of them: then its line is no other thing."""
    said = answer(tmp_path, "Header", page=WRITER, cart=CART)
    assert "ResponseWriter.Header" not in not_it(said)


def test_a_librarys_own_error_and_that_of_the_project(tmp_path: Path) -> None:
    use = """
        package shop
        type Lost struct{}
        func (Lost) Error() string { return "" }
        type Page struct{}
        func (Page) Error(code int) {}
        func Use(err error) { err.Error() }
        """
    assert open_lines(answer(tmp_path / "a", "Lost.Error", use=use)) == ["func Use(err error) { err.Error() }"]
    assert "error.Error 1" in not_it(answer(tmp_path / "b", "Page.Error", use=use))


def test_what_cgo_finds_is_not_called_a_librarys(tmp_path: Path) -> None:
    assert notes(tmp_path, 'package shop\n// int Header();\nimport "C"\nfunc Use() { C.Header() }\n') == {}


def test_the_field_that_an_embedded_type_gives_its_name_to(tmp_path: Path) -> None:
    use = 'package shop\nimport "net/http"\ntype Ask struct{ *http.Request }\nfunc Use(a Ask) { _ = a.Request }\n'
    said = answer(tmp_path, "Ask.Request", use=use)
    assert "_ = a.Request" in said and open_lines(said) == []


def test_a_name_of_a_librarys_package_and_a_key_of_its_struct(tmp_path: Path) -> None:
    use = """
        package shop
        import "net/http"
        func Use() {
            _ = http.Header{}
            _ = http.Response{Header: nil}
            http := Cart{}
            http.Header()
        }
        """
    said = answer(tmp_path, "Cart.Header", cart=CART, use=use)
    assert "Callers of Cart.Header [cart.go:3]: 1" in said and open_lines(said) == []
    assert "net/http.Header 1" in not_it(said) and "net/http.Response.Header 1" in not_it(said)


def notes(root: Path, use: str) -> dict:
    graph = link_module(root, {"cart.go": textwrap.dedent(CART), "use.go": textwrap.dedent(use)})
    node = graph.get_node("use.go:use.go:File")
    return (node.metadata or {}).get(NOTES, {}) if node is not None else {}


def test_only_names_of_the_project_are_noted(tmp_path: Path) -> None:
    use = 'package shop\nimport "net/http"\nfunc Use(r *http.Request) { r.Header.Set("a", r.Host) }\n'
    assert notes(tmp_path, use) == {"Header": [["net/http.Request.Header", "fixed", [[3, 30]]]]}


@pytest.mark.parametrize("value", ["t T", "c Cart", "e struct{ Header int }"])
def test_what_is_no_librarys_is_not_noted(tmp_path: Path, value: str) -> None:
    name = value.partition(" ")[0]
    assert notes(tmp_path, f"package shop\nfunc Use[T interface{{ Header() string }}]({value}) {{ _ = {name}.Header }}\n") == {}


SHOP = {
    "cart.go": CART,
    "use.go": """
        package shop
        import (
            "example.net/far"
            "net/http"
        )
        func Use(w http.ResponseWriter, r *http.Request) { w.Header(); _ = r.Host; far.Header() }
        """,
}
FITS = """
    func (c Cart) Write(b []byte) (int, error) { return 0, nil }
    func (c Cart) WriteHeader(code int) {}
    """


@pytest.mark.parametrize(
    "edit",
    [
        {
            "cart.go": CART.replace("string { return c.Name }", "http.Header { return nil }").replace(
                "shop\n", 'shop\n    import "net/http"\n'
            )
            + FITS
        },
        {"cart.go": CART.replace("Name string", "Name, Host string")},  # one name more, which the other file has beside a library's value
        {"cart.go": CART.replace("Header()", "Heading()")},  # one less
        {"cart.go": None},
        {"till.go": "package shop\ntype Host struct{}\n"},
        {"use.go": "package shop\nfunc Use() {}\n"},
        {"go.mod": "module shop\n\ngo 1.24\n\nrequire example.net/far v1.0.0\n"},
    ],
    ids=["comes to fit", "a name more", "a name less", "the file goes", "a file comes", "the user goes", "go.mod names a library"],
)
def test_an_update_notes_what_a_build_does(tmp_path: Path, edit: dict[str, str | None]) -> None:
    updated(tmp_path, SHOP, edit)
