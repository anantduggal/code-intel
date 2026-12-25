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


def asked(repo: Repo, db: Path, symbol: str) -> str:
    said = asyncio.run(create_mcp_server(db, repo_path=repo.path).call_tool("callers", {"symbol": symbol}))
    blocks = said[0] if isinstance(said, tuple) else said
    return "".join(block.text for block in blocks if isinstance(block, TextContent))


def answer(root: Path, symbol: str, files: dict[str, str] | None = None, **code: str) -> str:
    """What `callers` says of a symbol of a project with this code, each in a file of its name, and these files."""
    repo = Repo(root / "repo")
    for path, text in {
        "go.mod": "module shop\n\ngo 1.24\n",
        **(files or {}),
        **{f"{name}.go": text for name, text in code.items()},
    }.items():
        repo.write(path, textwrap.dedent(text).lstrip())
    repo.commit("shop")
    db = repo.path / ".code-intel" / "graph.db"
    build(repo.path, db, incremental=False)
    return asked(repo, db, symbol)


def open_lines(said: str) -> list[str]:
    """The code of the lines that the reader has to look at."""
    _before, found, after = said.partition(OPEN)
    return [line.partition(" | ")[2] for line in after.partition("\n\n")[0].splitlines() if line.startswith("- ")] if found else []


def notes(root: Path, use: str, files: dict[str, str] | None = None, **code: str) -> dict:
    """The words of `use.go` that are noted, in a project with this code and these files of others."""
    for path, text in (files or {}).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(textwrap.dedent(text).lstrip())
    needs = "go 1.24\nrequire example.net/far v1.0.0" if files else ""
    graph = link_module(root, {"use.go": use, **{f"{name}.go": text for name, text in code.items()}}, needs=needs)
    node = graph.get_node("use.go:use.go:File")
    return (node.metadata or {}).get(NOTES, {}) if node is not None else {}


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


FAR = {
    "go.mod": "module shop\n\ngo 1.24\n\nrequire example.net/far v1.0.0\n",
    "vendor/modules.txt": "# example.net/far v1.0.0\n## explicit\nexample.net/far\n",
    "vendor/example.net/far/far.go": """
        package far
        import "example.net/go-hooks"  // package hooks, which is not on this machine
        type Hook func()
        type Level int
        type Header map[string][]string
        type Tree []Tree
        type Box[T any] struct{ Held T }
        type List[T any] []T
        type Mixed any
        type Same = any
        type Config struct {
            Run func()
            ByName map[string]func()
            Hooks []Hook
            Code, Size int
            Names []*string
            Head Header
            At Level
            Any any
            Bag map[string]any
            Port interface{ Close() error }
            Mix Mixed
            Alike Same
            Rows List[List[func()]]
            Wood Tree
            Weight Mass
            Fail error
            Embeds struct{ Hook }
            Odd struct{ hooks.Handler }
            Keeps struct{ Run func() }
        }
        func (Config) Helps() func() { return nil }
        func (Config) Gives() any { return nil }
        func (Config) Serves() interface{ Close() error } { return nil }
        func (Config) Each() func(yield func() bool) { return nil }
        func (Config) Many() []func() { return nil }
        func (Config) Later() func() { return nil }
        func (Config) Hands() func() { return nil }
        func (Config) Counts() (int, string) { return 0, "" }
        func (Config) Fails() error { return nil }
        func Pick[T any](x T) T { return x }
        type Loader interface{ Load(n int, s string) }
        var OnExit Hook
        var Version = "1"
        var Known = []string{"a"}
        """,
    "vendor/example.net/far/far_linux.go": "package far\ntype Mass int\nfunc Start() {}\ntype Port interface{ Turn(h int) }\n",
    "vendor/example.net/far/far_windows.go": "package far\ntype Mass func()\nvar Start func()\ntype Port interface{ Turn(h uintptr) }\n",
}


@pytest.mark.parametrize(
    ("line", "name"),
    [
        ("c.Run()", "Run"),
        ("far.OnExit()", "OnExit"),
        ("_ = far.Config{Run: nil}", "Run"),
        ("c.Any.(func())()", "Any"),
        ("c.Helps()()", "Helps"),
    ],
)
def test_a_line_where_a_librarys_value_can_be_a_function_stays_open(tmp_path: Path, line: str, name: str) -> None:
    """The project's own can be in there, and by more ways than anybody can list: through an interface, an `any`, a list."""
    use = f'package shop\nimport "example.net/far"\nfunc {name}() {{}}\nfunc Use(c far.Config) {{\n\t{line}\n}}\n'
    assert line in open_lines(answer(tmp_path, name, files=FAR, use=use))


def test_a_librarys_field_in_a_method_of_a_type_of_that_name_is_not_the_type(tmp_path: Path) -> None:
    kit = 'package kit\nimport "example.net/far"\ntype Run struct{}\nfunc (r Run) With() far.Config { return far.Config{Run: nil} }\n'
    said = answer(tmp_path, "use.go:Run:Function", files={**FAR, "kit/kit.go": kit}, use="package shop\nfunc Run() {}\n")
    assert open_lines(said) == ["func (r Run) With() far.Config { return far.Config{Run: nil} }"]


def test_what_a_call_gives_back_can_be_a_function(tmp_path: Path) -> None:
    """Whatever the line does with it: `if f := c.Later(); f() {` runs what it kept, and who is given `c.Hands` can call it."""
    can = {"Helps": "run(c.Helps())", "Gives": "c.Gives().(func())()", "Serves": "c.Serves().Close()", "Pick": "far.Pick[Hook](run)()"} | {
        "Each": "for range c.Each() { show() }",
        "Many": "all(c.Many()...)",
        "Later": "f := c.Later()",
        "Hands": "pull(c.Hands)",
    }
    cannot = {"Counts": "show(c.Counts())", "Fails": "show(c.Fails().Error())"}
    names = can | cannot
    use = f"""
        package shop
        import "example.net/far"
        type Hook func()
        {"; ".join(f"func {name}() {{}}" for name in names)}
        func Use(c far.Config) {{ {"; ".join(names.values())} }}
        """
    assert {name: how for name, ((_whose, how, *_places),) in notes(tmp_path, use, FAR).items()} == dict.fromkeys(
        can, "value"
    ) | dict.fromkeys(cannot, "fixed")


def test_a_librarys_name_that_is_another_thing_in_another_build(tmp_path: Path) -> None:
    """A function here and a variable on Windows; an interface whose method takes another type there."""
    use = """
        package shop
        import "example.net/far"
        type Lamp struct{}
        func (Lamp) Turn(h uintptr) {}
        func Start() {}
        func Use(p far.Port) { far.Start(); p.Turn(1) }
        """
    assert notes(tmp_path, use, FAR) == {
        "Start": [["example.net/far.Start", "value", [[6, 27]], ["use.go:Start:Function"]]],
        "Turn": [["example.net/far.Port.Turn", "interface", [[6, 38]], ["use.go:Lamp.Turn:Method"]]],
    }


@pytest.mark.parametrize(
    ("hook", "body"),
    [
        ("func(s string)", "h(s)"),
        ("[]func(s string)", "for _, f := range h { f(s) }"),
        ("map[string]func(s string)", "h[s](s)"),
    ],
)
def test_an_own_type_of_functions_hands_a_call_on_to_a_method_of_any_signature(tmp_path: Path, hook: str, body: str) -> None:
    use = f"""
        package shop
        import "example.net/far"
        type hook {hook}
        func (h hook) Load(n int, s string) {{ {body} }}
        type Shelf struct{{}}
        func (Shelf) Load(s string) {{}}
        func Use(l far.Loader) {{ l.Load(1, "") }}
        """
    ((_whose, how, _places, ids),) = notes(tmp_path, use, FAR)["Load"]
    assert (how, ids) == ("interface", ["use.go:Shelf.Load:Method", "use.go:hook.Load:Method"])


def test_but_a_struct_around_the_interface_does_not(tmp_path: Path) -> None:
    use = """
        package shop
        import "example.net/far"
        type outer struct{ far.Loader }
        func (o outer) Load(n int, s string) { o.Loader.Load(n+1, s) }
        type Shelf struct{}
        func (Shelf) Load(s string) {}
        func Use(l far.Loader) { l.Load(1, "") }
        """
    assert [note[3:] for note in notes(tmp_path, use, FAR)["Load"]] == [[["use.go:outer.Load:Method"]]]


def test_a_handler_made_of_a_function_runs_where_it_is_served(tmp_path: Path) -> None:
    use = """
        package shop
        import "net/http"
        func Handler(w http.ResponseWriter, r *http.Request) {}
        func Use(w http.ResponseWriter, r *http.Request) {
            srv := &http.Server{Handler: http.HandlerFunc(Handler)}
            srv.Handler.ServeHTTP(w, r)
        }
        """
    assert "srv.Handler.ServeHTTP(w, r)" in open_lines(answer(tmp_path, "Handler", use=use))


def test_a_function_runs_at_the_method_of_what_it_is_made_into(tmp_path: Path) -> None:
    """`http.HandlerFunc.ServeHTTP` calls the function that it is: here the project's own of the same name."""
    use = """
        package shop
        import "net/http"
        func ServeHTTP(w http.ResponseWriter, r *http.Request) {}
        func Use(f http.HandlerFunc, h http.Handler, w http.ResponseWriter, r *http.Request) {
            f.ServeHTTP(w, r)
            h.ServeHTTP(w, r)
        }
        func Run() { Use(ServeHTTP, http.HandlerFunc(ServeHTTP), nil, nil) }
        """
    assert open_lines(answer(tmp_path, "ServeHTTP", use=use)) == ["f.ServeHTTP(w, r)", "h.ServeHTTP(w, r)"]


def test_a_field_that_can_hold_no_function_is_not_behind_a_librarys_value(tmp_path: Path) -> None:
    use = """
        package shop
        import "net/http"
        type Page struct{ Body string }
        func Use(p Page, resp *http.Response) {
            _ = p.Body
            resp.Body.Close()
        }
        """
    said = answer(tmp_path, "Page.Body", use=use)
    assert open_lines(said) == [] and "net/http.Response.Body 1" in not_it(said)


def test_which_types_can_be_a_function_or_have_one_in_them(tmp_path: Path) -> None:
    """Of the library's values: the kind of each note. Of the project's fields: which of them stand with it."""
    can = "Run ByName Hooks Any Bag Port Mix Alike Rows Weight Fail Embeds Odd OnExit Held".split()
    cannot = "Code Size Names Head At Wood Keeps Known".split()
    on = {"OnExit": "far", "Known": "far", "Held": "b"}
    said = "; ".join(f"_ = {on.get(name, 'c')}.{name}" for name in can + cannot)
    own = {"Text": "string", "List": "[]byte", "Inner": "struct{ Run func() }", "Near": "Level"} | {
        "Call": "func()",
        "Calls": "[]Hook",
        "Open": "any",
        "Reads": "io.Reader",
        "Lost": "gone",
        "Gone": "far.Missing",
    }
    use = f"""
        package shop
        import ("example.net/far"; "io"; "net/http")
        type Hook func()
        type Level int
        {"; ".join(f"func {name}() {{}}" for name in can + cannot)}
        {"; ".join(f"type {name} struct{{ Body {written} }}" for name, written in own.items())}
        func Use(c far.Config, b far.Box[func()], resp *http.Response) {{ {said}; resp.Body.Close() }}
        """
    found = {name: note[1:] for name, (note,) in notes(tmp_path, use, FAR).items()}
    assert {name: how for name, (how, *_places) in found.items()} == dict.fromkeys([*can, "Body"], "value") | dict.fromkeys(cannot, "fixed")
    assert found["Run"][2] == ["use.go:Run:Function"]
    assert found["Body"][2] == sorted(f"use.go:{name}.Body:Field" for name in ("Call", "Calls", "Open", "Reads", "Lost", "Gone"))


@pytest.mark.parametrize("where", ["vendor", "the download folder"])
def test_what_a_library_leans_on_arrives_after_the_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str) -> None:
    """`mid.Mux` embeds a type of a package that is not here, and whose name its path does not say: it may bring a function. Then it is here."""
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "downloads"))
    repo, db = Repo(tmp_path / "repo"), tmp_path / "repo" / ".code-intel" / "graph.db"
    listed = "# example.net/mid v1.0.0\n## explicit\nexample.net/mid\n"
    late = "# example.net/go-hooks v1.0.0\n## explicit\nexample.net/go-hooks\n"

    def arrives(module: str, text: str, modules: str) -> None:
        folder = repo.path / "vendor" / module if where == "vendor" else tmp_path / "downloads" / f"{module}@v1.0.0"
        folder.mkdir(parents=True)
        (folder / "a.go").write_text(text)
        if where == "vendor":
            repo.write("vendor/modules.txt", modules)

    needs = "require (\n\texample.net/go-hooks v1.0.0\n\texample.net/mid v1.0.0\n)\n"
    repo.write("go.mod", f"module shop\n\ngo 1.24\n\n{needs}")
    repo.write("use.go", 'package shop\n\nimport "example.net/mid"\n\nfunc Wide() {}\n\nfunc Use(s mid.Srv) { _ = s.Wide }\n')
    mid = 'package mid\n\nimport "example.net/go-hooks"\n\ntype Mux struct{ hooks.Handler }\n\ntype Srv struct{ Wide Mux }\n'
    arrives("example.net/mid", mid, listed)
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    assert open_lines(asked(repo, db, "Wide")) == ["func Use(s mid.Srv) { _ = s.Wide }"]
    arrives("example.net/go-hooks", "package hooks\n\ntype Handler int\n", listed + late)
    said = asked(repo, db, "Wide")
    assert open_lines(said) == [] and "example.net/mid.Srv.Wide 1" in not_it(said)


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


def test_a_type_that_is_not_found_can_be_an_alias_of_the_one(tmp_path: Path) -> None:
    """`golang.org/x/net/context.Context` is `context.Context`, and is not on this machine."""
    mine = """
        package shop
        import (
            "database/sql/driver"
            "golang.org/x/net/context"
        )
        type Mine struct{}
        func (Mine) Ping(c context.Context) error { return nil }
        func Use(p driver.Pinger) { p.Ping(nil) }
        """
    said = answer(tmp_path, "Mine.Ping", mine=mine)
    assert open_lines(said) == ["func Use(p driver.Pinger) { p.Ping(nil) }"]


def test_a_signature_that_is_not_known_whole_can_be_the_one(tmp_path: Path) -> None:
    """Neither `go-a` nor `go-b` is on this machine, so nothing says which of them is called `alpha`."""
    files = {
        "vendor/modules.txt": "# example.net/lib v1.0.0\n## explicit\nexample.net/lib\n",
        "vendor/example.net/lib/lib.go": 'package lib\nimport alpha "example.net/go-a"\ntype Doer interface{ Do(x alpha.T); Rest() }\n',
        "mine.go": 'package shop\nimport (\n"example.net/go-a"\n"example.net/go-b"\n)\ntype Mine struct{}\nfunc (Mine) Do(x alpha.T) {}\nvar _ beta.T\n',
        "other.go": "package shop\ntype Other struct{}\nfunc (Other) Do(n, m int) {}\n",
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
    lib = {
        "vendor/modules.txt": "# example.net/shop v1.0.0\n## explicit\nexample.net/shop/cart\n",
        "vendor/example.net/shop/cart/cart.go": "package cart\nfunc Header() {}\n",
    }
    graph = link_module(
        tmp_path, {"cart/cart.go": "package cart\nfunc Header() {}\n", "use.go": use, **(lib if is_named else {})}, needs=needs
    )
    node = graph.get_node("use.go:use.go:File")
    found = (node.metadata or {}).get(NOTES, {}) if node is not None else None
    assert found == ({"Header": [["example.net/shop/cart.Header", "fixed", [[3, 18]]]]} if is_named else {})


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


def test_that_somebody_hands_it_on_changes_nothing_at_a_map(tmp_path: Path) -> None:
    """`Request.Header` holds texts: `Cart.Header` cannot be in there."""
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
    assert notes(tmp_path, use, cart=CART) == {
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
    assert notes(tmp_path, 'package shop\n// int Header();\nimport "C"\nfunc Use() { C.Header() }\n', cart=CART) == {}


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


def test_only_names_of_the_project_are_noted(tmp_path: Path) -> None:
    use = 'package shop\nimport "net/http"\nfunc Use(r *http.Request) { r.Header.Set("a", r.Host) }\n'
    assert notes(tmp_path, use, cart=CART) == {"Header": [["net/http.Request.Header", "fixed", [[3, 30]]]]}


@pytest.mark.parametrize("value", ["t T", "c Cart", "e struct{ Header int }"])
def test_what_is_no_librarys_is_not_noted(tmp_path: Path, value: str) -> None:
    name = value.partition(" ")[0]
    assert notes(tmp_path, f"package shop\nfunc Use[T interface{{ Header() string }}]({value}) {{ _ = {name}.Header }}\n", cart=CART) == {}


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
    "page.go": """
        package shop
        import "net/http"
        type Page struct{ Body Text }
        var ErrAbortHandler = http.ErrAbortHandler
        func Done(r *http.Request) { r.Body.Close(); panic(http.ErrAbortHandler) }
        """,
    "body.go": "package shop\ntype Text string\n",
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
        {"make.go": 'package shop\nimport "net/http"\nfunc Make() http.Header { return nil }\n'},
        {"body.go": "package shop\ntype Text func()\n"},
        {"body.go": "package shop\ntype Text string\ntype Failure func() string\nfunc (f Failure) Error() string { return f() }\n"},
    ],
    ids=[
        "comes to fit",
        "a name more",
        "a name less",
        "the file goes",
        "a file comes",
        "the user goes",
        "go.mod names a library",
        "another type of a value",
        "a field can hold a function",
        "a function can be an error",
    ],
)
def test_an_update_notes_what_a_build_does(tmp_path: Path, edit: dict[str, str | None]) -> None:
    updated(tmp_path, SHOP, edit)


def test_a_file_that_does_not_import_the_library_hears_of_the_go_mod(tmp_path: Path) -> None:
    """`use.go` has a value of the library from `make.go`; then a folder outside the project stands for the library: nothing is known of that."""
    before = {
        "go.mod": "module shop\n\ngo 1.24\n\nrequire example.net/far v1.0.0\n",
        "vendor/modules.txt": "# example.net/far v1.0.0\n## explicit\nexample.net/far\n",
        "vendor/example.net/far/far.go": "package far\ntype Thing struct{}\nfunc (Thing) Header() {}\n",
        "cart.go": CART,
        "make.go": 'package shop\nimport "example.net/far"\nfunc Make() far.Thing { return far.Thing{} }\n',
        "use.go": "package shop\nfunc Use() { Make().Header() }\n",
    }
    followed = updated(tmp_path, before, {"go.mod": f"{before['go.mod']}\nreplace example.net/far => ../far\n"})
    assert {"make.go", "use.go"} <= followed and "cart.go" not in followed
