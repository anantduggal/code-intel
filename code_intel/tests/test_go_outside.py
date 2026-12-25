"""Of a package of another module only what a build asks for is read, and it says the same as the package read whole."""

from __future__ import annotations

import random
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from code_intel.tests.go_fixture import link_module
from code_intel.tests.test_go_keep import edit
from code_intel.tests.test_go_update import built, write
from pipeline.languages.go import _BY_NAME, GoPlugin
from pipeline.languages.go_modules import OtherModules
from pipeline.languages.go_tables import spelled

pytest.importorskip("tree_sitter_go")

NEEDS = "require example.com/table v1.2.0"
TABLE = "example.com/table@v1.2.0"
USE = 'package shop\nimport "example.com/table"\ntype Row struct{}\nfunc (r *Row) add() {}\nfunc use() { table.New(&Row{}).Last.add() }\n'
NEW = "package table\ntype Table[V any] struct{ Last V }\nfunc New[V any](first V) *Table[V] { return &Table[V]{} }\n"


@pytest.fixture
def downloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "downloads"
    folder.mkdir()
    monkeypatch.setenv("GOMODCACHE", str(folder))
    return folder


def put(folder: Path, files: dict[str, str]) -> None:
    for path, source in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(source)


def readers(monkeypatch: pytest.MonkeyPatch) -> list[GoPlugin]:
    """The plug-ins that read a package from outside from now on."""
    found: list[GoPlugin] = []
    read = GoPlugin._read_package

    def noted(plugin: GoPlugin, ipath: str, paths: list[Path]) -> None:
        found.append(plugin)
        read(plugin, ipath, paths)

    monkeypatch.setattr(GoPlugin, "_read_package", noted)
    return found


def test_only_the_names_that_are_asked_for_are_read(tmp_path: Path, downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    many = "".join(f"type Other{n} struct{{ Next *Other{n} }}\nfunc (o *Other{n}) Go() *Other{n} {{ return o }}\n" for n in range(40))
    put(downloads, {f"{TABLE}/table.go": NEW, f"{TABLE}/many.go": f"package table\n{many}"})
    found = readers(monkeypatch)
    (tmp_path / "shop").mkdir()
    graph = link_module(tmp_path / "shop", {"use.go": USE}, needs=NEEDS)
    assert graph.calls("use.go:use") == ["use.go:Row.add"]
    assert sorted(found[0]._packages["example.com/table"].types) == ["Table"]


# file -> text: what makes one declaration depend on another, or one line hold more than one
PACKAGES = {
    "one of each": {
        "a.go": """
            package table
            import "example.com/print"
            type Table[V any] struct { print.Printer; Last V }
            func (t *Table[V]) Get(key string) (V, bool) { return t.Last, true }
            func New() *Table[int] { return nil }
            var Shared = New()
            const Size = 4
            type Same = Table[string]
            type Reader interface { Read(p []byte) (n int, err error); print.Printer }
            """,
    },
    "in groups": {
        "a.go": """
            package table
            type (
                A struct { b B }
                B struct { A *A }
            )
            const (
                One Kind = iota
                Two
            )
            var x, Y = pair()
            var (
                Z = Y
                W A
            )
            """,
        "b.go": 'package table\ntype Kind int\nfunc (k Kind) String() string { return "" }\nfunc pair() (*A, *B) { return nil, nil }\nfunc (b B) Up() A { return *b.A }\n',
    },
    "another declaration in each build": {
        "a_linux.go": "package table\ntype File struct { fd int }\nfunc Open() *File { return nil }\nfunc (f *File) Close() error { return nil }\nvar Std, Err = Open(), Open()\n",
        "b_windows.go": "package table\ntype File struct { handle Handle }\ntype Handle uintptr\nfunc Open() *File { return nil }\nfunc (f *File) Close() error { return nil }\nvar Std = Open()\nvar Err Handle\n",
        "c.go": "//go:build !linux && !windows\n\npackage table\ntype File = Handle2\ntype Handle2 struct{}\nfunc (File) Close() error { return nil }\n",
    },
    "a method before its type, in another file": {
        "a.go": "package table\nfunc (r *Rows) Next() Rows { return *r }\n",
        "b.go": "package table\ntype Rows []Row\ntype Row struct{}\n",
    },
    "a dot import": {
        "a.go": 'package table\nimport . "example.com/print"\nfunc Get() Printer { return nil }\nfunc Own() Page { return Page{} }\n',
        "b.go": "package table\ntype Page struct{}\n",
    },
    "several on one line": {
        "a.go": "package table; type A struct{}; type B struct{ a A }\nfunc F() A { return A{} }; func G() B { return B{} }\n"
    },
    "a comment behind, and no last line end": {
        "a.go": 'package table // import "example.com/table"\ntype A struct{} // an A\nvar b = F() /* a\nB */\nfunc F() A { return A{} } // makes one'
    },
    "carriage returns": {
        "a.go": "package table\r\n\r\ntype A struct {\r\n\tB\r\n}\r\ntype B struct{}\r\nfunc F() A {\r\n\treturn A{}\r\n}\r\n"
    },
    "what does not parse": {
        "a.go": "package table\ntype A struct{\nfunc F() A { return A{} }\n",
        "b.go": "package table\ntype B struct{ a A }\n",
    },
    "a method with type parameters": {
        "a.go": "package table\ntype Shelf[K any] struct{}\nfunc (s *Shelf[K]) Find[V any](key K, or V) V { return or }\nfunc F() Shelf[int] { return Shelf[int]{} }\n"
    },
    "names of builtin types": {
        "a.go": "package table\ntype string struct{ n int }\ntype A struct{ s string }\n",
        "b.go": "package table\nfunc F() string { return string{} }\n",
    },
    "interfaces without a name": {
        "a.go": "package table\nfunc Of(x interface{ Close() error }) interface{ Read() int } { return nil }\ntype A struct{ C interface{ Close() error } }\n"
    },
    "a type inside a function": {
        "a.go": "package table\nfunc F() any { type row struct{ n int }; return row{1} }\nfunc G() any {\n\ttype row struct{ a A }\n\treturn row{}\n}\ntype A struct{}\n"
    },
}
PRINT = "package print\ntype Printer interface{ Print() Page }\ntype Page struct{}\nfunc Do() {}\n"


def importer(downloads: Path) -> tuple[GoPlugin, GoPlugin]:
    """The plug-in of a project that imports the package, and the one that reads packages from outside for it."""
    plugin = GoPlugin()
    plugin._others = OtherModules(downloads, {"": "module shop\nrequire (\n\texample.com/table v1.2.0\n\texample.com/print v1.0.0\n)\n"})
    assert plugin.package("example.com/table") is not None and plugin._read_from is not None
    return plugin, plugin._read_from


def everything(plugin: GoPlugin) -> Iterator[tuple[str, str]]:
    """What the tables say of a package, but for the order in which it was read."""
    package = plugin._packages["example.com/table"]
    for table in _BY_NAME:
        for name, held in sorted(getattr(package, table).items()):
            if "#" not in name:  # a type in a function, whose body is not read
                yield f"{table} {name}", spelled(held)
    yield "hides", spelled(package.hides)
    yield from ((f"signature {node}", spelled(key)) for node, key in sorted(plugin._sigs.items()))
    yield from ((f"alias {name}", spelled(keys)) for name, keys in sorted(plugin._alias_keys.items()))
    yield from (
        (f"functions of {path}", spelled(sorted(file.func_types))) for path, file in sorted(plugin._files.items()) if file.func_types
    )


@pytest.mark.parametrize("what", PACKAGES)
def test_name_by_name_says_the_same_as_the_package_read_whole(downloads: Path, what: str) -> None:
    files = {f"{TABLE}/{name}": textwrap.dedent(text).lstrip() for name, text in PACKAGES[what].items()}
    put(downloads, {**files, "example.com/print@v1.0.0/print.go": PRINT})

    _project, whole = importer(downloads)
    package, outline = whole._packages["example.com/table"], whole._outline("example.com/table")
    read = whole._parsed(whole._unread["example.com/table"].items)
    whole._join("example.com/table", read)
    names = sorted({name.partition(".")[0] for table in _BY_NAME for name in getattr(package, table) if "#" not in name})
    assert names
    assert outline.sure == (what not in ("several on one line", "what does not parse", "a comment behind, and no last line end"))

    for seed in range(4):
        order = [*names, "Nowhere"]
        random.Random(seed).shuffle(order)
        project, by_name = importer(downloads)
        for name in order:
            assert project.package("example.com/table", name) is by_name._packages["example.com/table"]
        assert dict(everything(by_name)) == dict(everything(whole)), order


def test_an_update_that_asks_for_another_name_reads_that_one_too(tmp_path: Path, downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    more = "type Page struct{ Row func() string }\nfunc Open() *Page { return nil }\nfunc Never() {}\n"
    put(downloads, {f"{TABLE}/table.go": NEW + more})
    files = {"go.mod": f"module shop\n\ngo 1.24\n{NEEDS}\n", "use.go": USE, "z.go": "package shop\nfunc Z() {}\n"}
    root = tmp_path / "shop"
    write(root, files)
    graph, _plugin = built(root)
    found = readers(monkeypatch)
    asks = 'package shop\nimport "example.com/table"\nfunc Z() { table.New(table.Open()).Last.Row(); table.New(&Row{}).Last.add() }\n'
    graph, _plugin = edit(root, graph, {"z.go": asks})
    kept = found[0]._unread["example.com/table"]
    assert {"New", "Table", "Open", "Page"} <= {name for name, number in kept.numbers.items() if number >= 0}
    assert "Never" not in kept.numbers and len(set(kept.texts)) == len(kept.texts)
    edit(root, graph, {"z.go": files["z.go"]})


@pytest.mark.parametrize(
    "more", ["", "\nfunc Count() int { return len(strings.Fields(`a`)) }\n"], ids=["alone", "beside another that uses the import"]
)
def test_a_declaration_that_stands_above_an_import(tmp_path: Path, more: str) -> None:
    """Go refuses such a file, but it may be on disk, and the build of the project goes on."""
    table = 'package table\n\nvar Name = strings.NewReader("a")\n\nimport "strings"\n\ntype Row struct{}\n\nfunc (Row) Add() {}\n' + more
    use = 'package shop\n\nimport "example.com/table"\n\nfunc use() { name := table.Name; name.Len(); pay() }\n\nfunc pay() {}\n'
    files = {
        "vendor/modules.txt": "# example.com/table v1.2.0\n## explicit\nexample.com/table\n",
        "vendor/example.com/table/table.go": table,
    }
    graph = link_module(tmp_path, files | {"shop.go": use}, needs=NEEDS)
    assert graph.calls("shop.go:use") == ["shop.go:pay"]
