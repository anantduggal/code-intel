"""An update of a Go project follows the calls of those files alone whose links can be other ones, and equals a build from nothing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.freshness.ask import up_to_date
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from pipeline.fingerprint import ChangedFileSet
from pipeline.languages import go, go_tables
from pipeline.languages.base import RepoCtx
from pipeline.languages.go import GoPlugin
from pipeline.languages.go_parse import parse_go
from pipeline.languages.go_types import GoType, InterfaceOf, TypeRef
from pipeline.parser import extract_file_symbols
from pipeline.source import read_source
from pipeline.symbol_table import SymbolTable
from pipeline.ts_parser import parse_file

pytest.importorskip("tree_sitter_go")

Files = Mapping[str, str | None]


def write(root: Path, files: Files) -> None:
    for path, source in files.items():
        at = root / path
        if source is None:
            at.unlink()
        else:
            at.parent.mkdir(parents=True, exist_ok=True)
            at.write_text(textwrap.dedent(source).lstrip())


def built(root: Path, before: KnowledgeGraph | None = None, changed: ChangedFileSet | None = None) -> tuple[KnowledgeGraph, GoPlugin]:
    graph, symtab, plugin = KnowledgeGraph(), SymbolTable(), GoPlugin()
    ctx = RepoCtx("shop", root, before=before, changed=changed)
    for path in sorted(p.relative_to(root).as_posix() for p in root.rglob("*.go")):
        graph.add_node(Node(f"{path}:{Path(path).name}:File", Path(path).name, NodeKind.FILE, path))
    for phase in (plugin.parse, plugin.resolve_imports, plugin.trace_calls):
        phase(graph, symtab, ctx)
    kept = json.loads(json.dumps(graph.kept))  # a database keeps text, numbers, lists and mappings by text alone
    assert kept == graph.kept
    graph.kept = kept
    return graph, plugin


def assert_equal(graph: KnowledgeGraph, fresh: KnowledgeGraph) -> None:
    """In every node, link, metadata and their order, and in what is kept for the next update; this may know of more packages that were
    looked for outside than are needed now, and of more names of one."""
    kept, wanted = (json.loads(json.dumps(each.kept["go"])) for each in (graph, fresh))
    assert kept.pop("others").items() >= wanted.pop("others").items()
    of_names, wanted_of_names = (
        {
            (path, name): (key, texts[at] if at >= 0 else "")
            for path, (key, names, texts) in each.pop("outside").items()
            for name, at in names.items()
        }
        for each in (kept, wanted)
    )
    assert of_names.items() >= wanted_of_names.items()
    assert [vars(n) for n in graph.iter_nodes()] == [vars(n) for n in fresh.iter_nodes()]
    assert [vars(e) for e in graph.iter_edges()] == [vars(e) for e in fresh.iter_edges()]
    assert kept == wanted


def updated(root: Path, before: Files, edit: Files) -> set[str]:
    """The files that an update follows after an edit; it is compared with a build from nothing."""
    write(root, {"go.mod": "module shop\n\ngo 1.24\n", **before})
    first, _plugin = built(root)
    there = {path for path in edit if (root / path).exists()}
    write(root, edit)
    changed = ChangedFileSet(
        added=sorted(edit.keys() - there),
        modified=sorted(p for p in there if edit[p] is not None),
        removed=sorted(p for p in there if edit[p] is None),
    )
    graph, plugin = built(root, first, changed)
    fresh, _plugin = built(root)
    assert_equal(graph, fresh)
    return set(plugin.followed)


SHOP = {
    "cart/cart.go": """
        package cart
        type Cart struct{ n int }
        func New() *Cart { return &Cart{} }
        func (c *Cart) Total() int { return c.n }
        """,
    "till/till.go": """
        package till
        import "shop/cart"
        func Sum() int { return cart.New().Total() }
        """,
    "other/other.go": "package other\nfunc Beside() int { return one() }\nfunc one() int { return 1 }\n",
}


def test_an_edit_in_a_body_follows_that_file_alone(tmp_path: Path) -> None:
    edit = {
        "cart/cart.go": "// A line above.\n"
        + textwrap.dedent(SHOP["cart/cart.go"]).lstrip().replace("return c.n", "n := c.n; return n + len(New().Total())")
    }
    assert updated(tmp_path, SHOP, edit) == {"cart/cart.go"}


def test_an_import_more_is_nobody_elses_matter(tmp_path: Path) -> None:
    text = textwrap.dedent(SHOP["cart/cart.go"]).lstrip()
    edit = {
        "cart/cart.go": text.replace("package cart\n", 'package cart\nimport "shop/other"\n').replace("return c.n", "return other.Beside()")
    }
    assert updated(tmp_path, SHOP, edit) == {"cart/cart.go"}


LEFT = "package {0}\ntype T struct{{}}\nfunc New() T {{ return T{{}} }}\nfunc (T) Run() {{}}\n"
BOX = "package shop\ntype Red struct{}\nfunc (Red) Run() {}\ntype Blue struct{}\nfunc (Blue) Run() {}\ntype Box[T any] struct{ Value T }\n"

#: what: (the project, the edit, the files that have to be followed beside the edited ones; what stands in z.go is never among them)
EDITS: dict[str, tuple[Files, Files, set[str]]] = {
    "an import under the same name leads elsewhere": (  # the text of the variable stays, its type is another one
        {
            "left/l.go": LEFT.format("left"),
            "right/r.go": LEFT.format("right"),
            "a.go": 'package shop\nimport side "shop/left"\nvar Current = side.New()\n',
            "b.go": "package shop\nfunc Bill() { Current.Run() }\n",
        },
        {"a.go": 'package shop\nimport side "shop/right"\nvar Current = side.New()\n'},
        {"b.go"},
    ),
    "a type argument of a result": (
        {
            "box.go": BOX,
            "a.go": "package shop\nfunc Make() Box[Red] { panic(1) }\n",
            "b.go": "package shop\nfunc use() { Make().Value.Run() }\n",
        },
        {"a.go": "package shop\nfunc Make() Box[Blue] { panic(1) }\n"},
        {"b.go"},
    ),
    "what an embedded type embeds": (
        {
            "a.go": "package shop\ntype A struct{ B }\nfunc New() A { return A{} }\n",
            "b.go": "package shop\ntype B struct{ X }\n",
            "x.go": "package shop\ntype X struct{}\nfunc (X) Run() {}\ntype Y struct{}\nfunc (Y) Run() {}\n",
            "use.go": "package shop\nfunc use() { New().Run() }\n",
        },
        {"b.go": "package shop\ntype B struct{ Y }\n"},
        {"use.go"},
    ),
    "a method that makes a type an error": (
        {
            "a.go": "package shop\ntype Missing struct{}\nfunc (*Missing) Text() string { return `` }\nfunc New() *Missing { return nil }\n",
            "b.go": "package shop\nfunc find() error { return New() }\n",
        },
        {"a.go": "package shop\ntype Missing struct{}\nfunc (*Missing) Error() string { return `` }\nfunc New() *Missing { return nil }\n"},
        {"b.go"},
    ),
    "a type that names nothing of the interface it fits": (
        {
            "a.go": "package shop\ntype Closer interface{ Close() }\nfunc shut(c Closer) { c.Close() }\n",
            "b.go": "package shop\ntype Lamp struct{}\n",
        },
        {"b.go": "package shop\ntype Lamp struct{}\nfunc (Lamp) Close() {}\n"},
        set(),  # which types fit is worked out for the whole project, and the call stays as it is
    ),
    "a type that brings a method to an interface from outside": (
        {
            "a.go": 'package shop\nimport "net/http"\nfunc say(w http.ResponseWriter) { w.Write(nil) }\n',
            "b.go": 'package shop\nimport "net/http"\ntype Loud struct{ in http.ResponseWriter }\nfunc (Loud) Write([]byte) (int, error) { return 0, nil }\n',
        },
        {
            "b.go": 'package shop\nimport "net/http"\ntype Loud struct{ http.ResponseWriter }\nfunc (Loud) Write([]byte) (int, error) { return 0, nil }\n'
        },
        {"a.go"},
    ),
    "a name that a dot import brought is declared here": (
        {
            "kit/kit.go": "package kit\nfunc Open() {}\nfunc Shut() {}\n",
            "a.go": 'package shop\nimport . "shop/kit"\nfunc use() { Open(); Shut() }\n',
            "b.go": "package shop\n",
        },
        {"b.go": "package shop\nfunc Open() {}\n"},
        {"a.go"},
    ),
    "the language's own name is declared here": (
        {"a.go": "package shop\nfunc use(x []int) { _ = max(1, 2) }\n", "b.go": "package shop\n"},
        {"b.go": "package shop\nfunc max(a, b int) int { return a }\n"},
        {"a.go"},
    ),
    "a second declaration for another system": (
        {"open.go": "package shop\nfunc open() {}\n", "a.go": "package shop\nfunc use() { open() }\n"},
        {"open.go": "//go:build !windows\n\npackage shop\nfunc open() {}\n", "open_windows.go": "package shop\nfunc open() {}\n"},
        {"a.go"},
    ),
    "a package gets another name": (
        {
            "kit/kit.go": "package kit\nfunc Open() {}\n",
            "a.go": 'package shop\nimport "shop/kit"\nfunc use() { kit.Open(); tool.Open() }\nvar tool other\ntype other struct{}\nfunc (other) Open() {}\n',
        },
        {"kit/kit.go": "package tool\nfunc Open() {}\n"},
        {"a.go"},
    ),
    "a package is there now": (
        {"a.go": 'package shop\nimport "shop/kit"\nfunc use() { kit.Open() }\n'},
        {"kit/kit.go": "package kit\nfunc Open() {}\n"},
        {"a.go"},
    ),
    "a file goes": (
        {
            "a.go": "package shop\nfunc use() { one(); two() }\n",
            "b.go": "package shop\nfunc one() {}\n",
            "c.go": "package shop\nfunc two() {}\n",
        },
        {"b.go": None},
        {"a.go"},
    ),
    "a function moves to another file": (
        {"a.go": "package shop\nfunc use() { one() }\n", "b.go": "package shop\nfunc one() {}\n", "c.go": "package shop\n"},
        {"b.go": "package shop\n", "c.go": "package shop\nfunc one() {}\n"},
        {"a.go"},
    ),
    "a second program in the folder": (
        {
            "cmd/a.go": "package main\nfunc main() { help() }\n",
            "cmd/b.go": "package main\nfunc help() {}\n",
            "cmd/c.go": "package main\nfunc other() { help() }\n",
        },
        {"cmd/c.go": "package main\nfunc main() { help() }\n"},
        {"cmd/a.go", "cmd/b.go"},
    ),
    "a constant of a group gets its type from another one": (
        {
            "a.go": "package shop\ntype Red int\nfunc (Red) Say() {}\ntype Blue int\nfunc (Blue) Say() {}\nconst (\n\tOne Red = iota\n\tTwo\n)\n",
            "b.go": "package shop\nfunc use() { Two.Say() }\n",
        },
        {
            "a.go": "package shop\ntype Red int\nfunc (Red) Say() {}\ntype Blue int\nfunc (Blue) Say() {}\nconst (\n\tOne Blue = iota\n\tTwo\n)\n"
        },
        {"b.go"},
    ),
    "an alias stands for something else": (
        {
            "a.go": "package shop\ntype Now = Red\ntype Red struct{}\nfunc (Red) Say() {}\ntype Blue struct{}\nfunc (Blue) Say() {}\n",
            "b.go": "package shop\ntype Lamp struct{ on Now }\n",
            "c.go": "package shop\nfunc use(l Lamp) { l.on.Say() }\n",
        },
        {"a.go": "package shop\ntype Now = Blue\ntype Red struct{}\nfunc (Red) Say() {}\ntype Blue struct{}\nfunc (Blue) Say() {}\n"},
        {"b.go", "c.go"},
    ),
    "an interface asks for more": (
        {
            "a.go": "package shop\ntype Store interface{ Load() }\nfunc take(s Store) {}\n",
            "b.go": "package shop\ntype Disk struct{}\nfunc (Disk) Load() {}\nfunc (Disk) Save() {}\n",
            "c.go": "package shop\nfunc use() { take(Disk{}) }\n",
        },
        {"a.go": "package shop\ntype Store interface{ Load(); Save() }\nfunc take(s Store) {}\n"},
        {"c.go"},
    ),
    "a constraint asks for another method": (
        {
            "a.go": "package shop\ntype Says interface{ Say() }\ntype Red struct{}\nfunc (Red) Say() {}\nfunc (Red) Cry() {}\n",
            "b.go": "package shop\nfunc each[T Says](all []T) {}\n",
            "c.go": "package shop\nfunc use() { each([]Red{}) }\n",
        },
        {"a.go": "package shop\ntype Says interface{ Cry() }\ntype Red struct{}\nfunc (Red) Say() {}\nfunc (Red) Cry() {}\n"},
        {"b.go", "c.go"},
    ),
    "the file asks of an interface written in place": (
        {
            "a.go": 'package shop\nimport "io"\nfunc shut(c interface{ io.Closer; Flush() }) { c.Close() }\n',
            "b.go": "package shop\ntype Disk struct{}\nfunc (Disk) Close() error { return nil }\n",
        },
        {"b.go": "package shop\ntype Disk struct{}\nfunc (Disk) Close() error { return nil }\nfunc (Disk) Flush() {}\n"},
        {"a.go"},
    ),
    "a constant moves to another file": (
        {"a.go": "package shop\nconst Limit = 4\n", "b.go": "package shop\nfunc Bill() int { return Limit }\n", "c.go": "package shop\n"},
        {"a.go": "package shop\n", "c.go": "package shop\nconst Limit = 4\n"},
        {"b.go"},
    ),
    "a constant of another package gets one for each system": (
        {
            "conf/a.go": "package conf\nconst Limit = 4\n",
            "b.go": 'package shop\nimport "shop/conf"\nfunc Bill() int { return conf.Limit }\n',
        },
        {"conf/a.go": None, "conf/a_linux.go": "package conf\nconst Limit = 4\n", "conf/a_windows.go": "package conf\nconst Limit = 5\n"},
        {"b.go"},
    ),
    "a variable that is set elsewhere goes away": (
        {"a.go": "package shop\nvar count int\n", "b.go": "package shop\nfunc Bill() { count = 4 }\n"},
        {"a.go": "package shop\n"},
        {"b.go"},
    ),
    "a field moves into a type that is embedded": (
        {
            "a.go": "package shop\ntype Till struct{ count int }\n",
            "b.go": "package shop\nfunc Bill(t Till) int { return t.count }\n",
        },
        {"a.go": "package shop\ntype Base struct{ count int }\ntype Till struct{ Base }\n"},
        {"b.go"},
    ),
    "a field behind the result of a function": (  # b.go says neither the type nor the one that it embeds
        {
            "a.go": "package shop\nfunc Make() *Till { return nil }\n",
            "b.go": "package shop\nfunc Bill() int { return Make().Count }\n",
            "base/x.go": "package base\ntype Base struct{ Count int }\n",
            "base/y.go": "package base\n",
            "till.go": 'package shop\nimport "shop/base"\ntype Till struct{ base.Base }\n',
        },
        {"base/x.go": "package base\n", "base/y.go": "package base\ntype Base struct{ Count int }\n"},
        {"b.go"},
    ),
    "the struct inside a field gets a name": (
        {
            "a.go": "package shop\ntype Till struct{ box struct{ n int } }\n",
            "b.go": "package shop\nfunc Bill(t *Till) { t.box.n = 4 }\n",
        },
        {"a.go": "package shop\ntype Box struct{ n int }\ntype Till struct{ box Box }\n"},
        {"b.go"},
    ),
    "the fields of a literal change places": (
        {
            "a.go": "package shop\ntype Till struct{ count, limit int }\n",
            "b.go": "package shop\nfunc Make() Till { return Till{4, 5} }\n",
        },
        {"a.go": "package shop\ntype Till struct{ limit, count int }\n"},
        {"b.go"},
    ),
    "the type of one system gets a field that another one has": (
        {
            "a_linux.go": "package shop\ntype Till struct{ count int }\n",
            "a_windows.go": "package shop\ntype Till struct{ other int }\n",
            "b.go": "package shop\nfunc Bill(t Till) int { return t.count }\n",
        },
        {"a_windows.go": "package shop\ntype Till struct{ other, count int }\n"},
        {"b.go"},
    ),
    "a constant of one system becomes one of all": (
        {
            "a_linux.go": "package shop\nconst Limit = 4\n",
            "a_windows.go": "package shop\n",
            "b.go": "package shop\nfunc Bill() int { return Limit }\n",
        },
        {"a_windows.go": "package shop\nconst Limit = 5\n"},
        {"b.go"},
    ),
    "a field of a type that a function declares": (
        {
            "a.go": "package shop\nfunc Rows() int {\n\ttype row struct{ count int }\n\tr := row{4}\n\treturn r.count\n}\n",
            "b.go": "package shop\nfunc Bill() int { return Rows() }\n",
        },
        {"a.go": "package shop\nfunc Rows() int {\n\ttype row struct{ first, count int }\n\tr := row{4, 5}\n\treturn r.count\n}\n"},
        set(),
    ),
    "a type takes over the fields of another": (
        {
            "a.go": "package shop\ntype One struct{ count int }\ntype Two struct{ count int }\ntype Till One\n",
            "b.go": "package shop\nfunc Bill(t Till) int { return t.count }\n",
        },
        {"a.go": "package shop\ntype One struct{ count int }\ntype Two struct{ count int }\ntype Till Two\n"},
        {"b.go"},
    ),
    "a field comes before the method without export of another package": (
        {
            "box/a.go": "package box\ntype Node interface{ node(); Name() string }\n",
            "a.go": 'package shop\nimport "shop/box"\ntype own struct{ box.Node }\n',
            "b.go": 'package shop\nimport "shop/box"\nfunc give(all, more []box.Node) []box.Node { all = append(all, own{}); return append(all, more...) }\n',
        },
        {"a.go": 'package shop\nimport "shop/box"\ntype own struct{ box.Node; node int }\n'},
        {"b.go"},
    ),
    "a constant has the name of one from a dot import": (
        {
            "conf/a.go": "package conf\nconst Limit = 4\n",
            "b.go": 'package shop\nimport . "shop/conf"\nfunc Bill() int { return Limit + Other }\n',
            "c.go": "package shop\nconst Other = 1\n",
        },
        {"conf/a.go": "package conf\nconst Other = 4\n", "c.go": "package shop\nconst Limit = 1\n"},
        {"b.go"},
    ),
}
Z = "package z\n\nfunc Alone() int { return beside() }\n\nfunc beside() int { return 1 }\n"


@pytest.mark.parametrize("what", EDITS)
def test_what_an_edit_changes_for_other_files(tmp_path: Path, what: str) -> None:
    before, edit, others = EDITS[what]
    edited = {path for path, text in edit.items() if text is not None}
    assert updated(tmp_path, {**before, "z/z.go": Z}, edit) >= edited | others
    assert "z/z.go" not in updated(tmp_path, edit={path: before.get(path) for path in edit}, before={}), "and back again"


MOD = "module shop\n\ngo 1.24\n"
TABLE = "example.com/table"
#: A package of another module gives back one of two types of the project; its text has the same size for both.
PICK = "package {0}\nfunc Pick[T, U any](t T, u U) {1} {{ panic(1) }}\n"
PAINTS = {
    "red/red.go": "package red\ntype Red struct{}\nfunc (Red) Paint() {}\n",
    "tan/tan.go": "package tan\ntype Tan struct{}\nfunc (Tan) Paint() {}\n",
}
ROW = 'package shop\nimport "{0}"\nimport "shop/red"\nimport "shop/tan"\nfunc row() {{ {1}.Pick(red.Red{{}}, tan.Tan{{}}).Paint() }}\n'
RED, TAN = "red/red.go:Red.Paint:Method", "tan/tan.go:Tan.Paint:Method"
#: A change of what go.mod and its like say: (the project beside SHOP, the change, the files that are followed again).
SETTINGS: dict[str, tuple[Files, Files, set[str]]] = {
    "a require line that no file imports": ({}, {"go.mod": MOD + "\nrequire example.com/nobody v1.2.0\n"}, set()),
    "another name of the module": ({}, {"go.mod": MOD.replace("shop", "store")}, {"cart/cart.go", "other/other.go", "till/till.go"}),
    "another version of a module, two folders deep in it": (
        {
            "go.mod": MOD + f"\nrequire {TABLE} v1.2.0\n",
            "row.go": ROW.format(f"{TABLE}/a/b", "b"),
            **PAINTS,
        },
        {"go.mod": MOD + f"\nrequire {TABLE} v1.3.0\n"},
        {"row.go"},
    ),
    "a module is replaced by a folder of the project": (
        {
            "go.mod": MOD + f"\nrequire {TABLE} v1.2.0\n",
            "own/go.mod": f"module {TABLE}\n",
            "own/a/b/b.go": PICK.format("b", "U"),
            "row.go": ROW.format(f"{TABLE}/a/b", "b"),
            **PAINTS,
        },
        {"go.mod": MOD + f"\nrequire {TABLE} v1.2.0\n\nreplace {TABLE} => ./own\n"},
        set(),
    ),
    "a folder becomes a module of its own": ({}, {"cart/go.mod": "module example.com/cart\n\ngo 1.24\n"}, {"cart/cart.go", "till/till.go"}),
    "an older Go": (
        {
            "new.go": "//go:build go1.21\n\npackage shop\nfunc pick() int { return 1 }\n",
            "old.go": "//go:build !go1.21\n\npackage shop\nfunc pick() int { return 2 }\n",
            "use.go": "package shop\nfunc Use() int { return pick() }\n",
        },
        {"go.mod": MOD.replace("1.24", "1.18")},
        {*SHOP, "new.go", "old.go", "use.go"},
    ),
    "a go.work comes": (
        {"lib/go.mod": "module example.com/lib\n\ngo 1.24\n", "lib/l.go": "package lib\nfunc Lib() {}\n"},
        {"go.work": "go 1.24\n\nuse (\n\t.\n\t./lib\n)\n"},
        set(),
    ),
    "a vendor folder comes": (
        {
            "go.mod": MOD + f"\nrequire {TABLE} v1.9.0\n",
            "row.go": ROW.format(f"{TABLE}/a/b", "b"),
            **PAINTS,
        },
        {
            "vendor/modules.txt": f"# {TABLE} v1.9.0\n## explicit\n{TABLE}/a/b\n",
            f"vendor/{TABLE}/a/b/b.go": PICK.format("b", "T"),
        },
        {"row.go"},
    ),
}


#: Whom `row` calls before and after such a change.
PAINTED: dict[str, tuple[str | None, str | None]] = {
    "another version of a module, two folders deep in it": (RED, TAN),
    "a module is replaced by a folder of the project": (TAN, TAN),
    "a vendor folder comes": (None, RED),
}


def _painted(graph: KnowledgeGraph, user: str = "row.go:row:Function") -> str | None:
    return next((e.target_id for e in graph.get_edges(EdgeType.CALLS, user) if e.target_id in (RED, TAN)), None)


@pytest.mark.parametrize("what", SETTINGS)
def test_what_go_mod_says_is_asked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    """Go gets what the last build kept also after such a change, for each run asks these files again."""
    downloads, root = tmp_path / "downloads", tmp_path / "shop"
    monkeypatch.setenv("GOMODCACHE", str(downloads))
    for version, given in (("v1.2.0", "T"), ("v1.3.0", "U")):
        write(downloads / f"{TABLE}@{version}", {"a/b/b.go": PICK.format("b", given)})
    before, edit, followed = SETTINGS[what]
    again = updated(root, {**SHOP, **before}, edit)
    assert again == followed
    back = {path: {"go.mod": MOD, **before}.get(path) for path in edit}
    after = _painted(built(root)[0])
    updated(root, {**SHOP, **before, **edit}, back)
    assert (_painted(built(root)[0]), after) == PAINTED.get(what, (None, None))


def test_a_build_after_a_require_line_that_nobody_imports_follows_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, followed, read = Repo(tmp_path / "repo"), [], []
    write(repo.path, {"go.mod": MOD, **SHOP})
    repo.commit("shop")
    updated, fresh = tmp_path / "updated" / "graph.db", tmp_path / "fresh" / "graph.db"
    build(repo.path, updated, incremental=False)
    trace, parse_file = GoPlugin.trace_calls, GoPlugin._parse_file

    def noted(plugin: GoPlugin, *args: object) -> KnowledgeGraph:
        graph = trace(plugin, *args)
        followed.append(plugin.followed)
        return graph

    def parsed(plugin: GoPlugin, folder: go.FolderRead, item: go.Item) -> None:
        read.append(item.path)
        parse_file(plugin, folder, item)

    with monkeypatch.context() as patch:
        patch.setattr(GoPlugin, "trace_calls", noted)
        patch.setattr(GoPlugin, "_parse_file", parsed)
        repo.write("go.mod", MOD + "\nrequire example.com/nobody v1.2.0\n")
        build(repo.path, updated, incremental=True)
        assert (followed, read) == ([[]], [])
        repo.write("go.mod", MOD.replace("shop", "store"))
        build(repo.path, updated, incremental=True)
        assert len(followed[1]) == len(read) == len(SHOP)
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(updated, fresh)


@pytest.mark.parametrize(
    "what", ["the settings of Go and of Rust in one save", "a folder beside the project that takes the place of a module"]
)
def test_a_build_after_other_settings_equals_one_from_nothing(tmp_path: Path, what: str) -> None:
    repo, beside = Repo(tmp_path / "repo"), tmp_path / "own"
    own = 'package b\nimport "shop/{0}"\nfunc New() {0}.{1} {{ return {0}.{1}{{}} }}\n'
    write(beside, {"go.mod": f"module {TABLE}\n", "a/b/b.go": own.format("red", "Red")})
    write(
        repo.path,
        {
            "go.mod": MOD + (f"\nrequire {TABLE} v1.2.0\n\nreplace {TABLE} => ../own\n" if what.startswith("a folder") else ""),
            "row.go": f'package shop\nimport "{TABLE}/a/b"\nfunc row() {{ b.New().Paint() }}\n',
            "red/red.go": "package red\ntype Red struct{}\nfunc (Red) Paint() {}\n",
            "tan/tan.go": "package tan\ntype Tan struct{}\nfunc (Tan) Paint() {}\n",
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": "pub fn total() -> u32 { 1 }\n",
            "tests/all.rs": "use shop::total;\n\nfn all() -> u32 { total() }\n",
            **SHOP,
        },
    )
    repo.commit("shop")
    updated, fresh = tmp_path / "updated" / "graph.db", tmp_path / "fresh" / "graph.db"
    build(repo.path, updated, incremental=False)
    if what.startswith("a folder"):
        write(beside, {"a/b/b.go": own.format("tan", "Tan")})  # of the same size
    else:
        write(
            repo.path,
            {"go.mod": MOD.replace("shop", "store"), "Cargo.toml": '[package]\nname = "store"\nversion = "0.1.0"\nedition = "2021"\n'},
        )
    build(repo.path, updated, incremental=True)
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(updated, fresh)


CAN = "package d\ntype Can[T, U any] struct{{}}\nfunc (Can[T, U]) Open() {0} {{ panic(1) }}\n"
VENDORED: dict[str, str] = {
    "go.mod": MOD + f"\nrequire {TABLE} v1.9.0\n",
    "vendor/modules.txt": f"# {TABLE} v1.9.0\n## explicit\n{TABLE}/a\n{TABLE}/b\n{TABLE}/c\n{TABLE}/d\n",
    f"vendor/{TABLE}/a/a.go": PICK.format("a", "T"),
    f"vendor/{TABLE}/b/b.go": PICK.format("b", "T"),
    f"vendor/{TABLE}/c/c.go": f'package c\nimport "{TABLE}/d"\nfunc Get[T, U any](t T, u U) d.Can[T, U] {{ return d.Can[T, U]{{}} }}\n',
    f"vendor/{TABLE}/d/d.go": CAN.format("T"),
    "can.go": ROW.format(f"{TABLE}/c", "c").replace("row()", "can()").replace("c.Pick(", "c.Get(").replace(").Paint", ").Open().Paint"),
    **PAINTS,
    "row.go": ROW.format(f"{TABLE}/a", "a"),
    "lone.go": "package shop\nfunc lone() int { return 1 }\n",
    "py/one.py": "def one():\n    return 1\n",
    "web/two.ts": "export function two() {\n  return 2\n}\n",
}
#: What changes in a project with a `vendor` folder, the Go files that are followed again, and whom `row` and `can` call then.
VENDOR_EDITS: dict[str, tuple[Files, set[str], str | None, str | None]] = {
    "a file of the project": ({"lone.go": "package shop\nfunc lone() int { return 2 }\n"}, {"lone.go"}, RED, RED),
    "a type in a package that a file asks for": ({f"vendor/{TABLE}/a/a.go": PICK.format("a", "U")}, {"row.go"}, TAN, RED),
    "a package that no file asks for": ({f"vendor/{TABLE}/b/b.go": PICK.format("b", "U")}, set(), RED, RED),
    "a package that a file reaches through another one": ({f"vendor/{TABLE}/d/d.go": CAN.format("U")}, {"can.go"}, RED, TAN),
    "a package goes": ({f"vendor/{TABLE}/a/a.go": None}, {"row.go"}, None, RED),
}


def _followed(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[str]]:
    """The Go files that are followed from now on, and the files of other languages that are parsed."""
    followed: list[str] = []
    parsed: list[str] = []
    trace = GoPlugin.trace_calls

    def noted(plugin: GoPlugin, *args: object) -> KnowledgeGraph:
        graph = trace(plugin, *args)
        followed.extend(plugin.followed)
        return graph

    monkeypatch.setattr(GoPlugin, "trace_calls", noted)
    for run in (extract_file_symbols, parse_file):
        for module in [m for m in sys.modules.values() if getattr(m, run.__name__, None) is run]:
            monkeypatch.setattr(module, run.__name__, lambda *args, run=run, **kwargs: parsed.append(str(args[0])) or run(*args, **kwargs))
    return followed, parsed


@pytest.mark.parametrize("how", ["a review", "a build", "a question"])
@pytest.mark.parametrize("what", VENDOR_EDITS)
def test_a_vendor_folder_is_no_reason_to_begin_anew(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str, how: str) -> None:
    repo, (edit, again, row, can) = Repo(tmp_path / "repo"), VENDOR_EDITS[what]
    write(repo.path, VENDORED)
    first = repo.commit("shop")
    db, fresh, cache = repo.path / ".code-intel" / "graph.db", tmp_path / "fresh" / "graph.db", tmp_path / "cache"
    if how == "a review":
        with SnapshotBuilder(repo.path, cache_dir=cache) as builder:  # its folder is gone when the next one begins
            builder.at(first)
    else:
        build(repo.path, db, incremental=False)
    write(repo.path, edit)
    second = repo.commit("edit")
    with monkeypatch.context() as patch:
        followed, parsed = _followed(patch)
        if how == "a review":
            with SnapshotBuilder(repo.path, cache_dir=cache) as builder:
                graph = builder.at(second).graph
        elif how == "a build":
            assert "Incremental build complete" in build(repo.path, db, incremental=True)
        else:
            up_to_date(db)
        assert (set(followed), parsed) == (again, [])
    if how == "a review":
        with SnapshotBuilder(repo.path) as builder:
            anew = builder.at(second).graph
        links, wanted = (Counter(json.dumps(vars(e), sort_keys=True) for e in each.iter_edges()) for each in (graph, anew))
        assert links == wanted
    else:
        graph = load(db)
        build(repo.path, fresh, incremental=False)
        assert not stored_db_diff(db, fresh)
        with monkeypatch.context() as patch:
            followed, _nothing = _followed(patch)
            build(repo.path, db, incremental=True)
            up_to_date(db)
            assert not followed, "nothing has changed since"
    assert (_painted(graph), _painted(graph, "can.go:can:Function")) == (row, can)


@pytest.mark.parametrize("named", ["by its own path", "through a link"])
@pytest.mark.parametrize("how", ["a review", "a build"])
def test_a_project_behind_a_link_keeps_its_vendor_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, named: str) -> None:
    """Asked once by one name and once by the other, and with the scratch folder of a review behind a link, too."""
    repo, link, scratch = Repo(tmp_path / "repo"), tmp_path / "link", tmp_path / "scratch"
    write(repo.path, VENDORED)
    first = repo.commit("shop")
    link.symlink_to(repo.path)
    (tmp_path / "real").mkdir()
    scratch.symlink_to(tmp_path / "real")
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    one, other = (link, repo.path) if named == "through a link" else (repo.path, link)
    cache, db = tmp_path / "cache", repo.path / ".code-intel" / "graph.db"
    if how == "a review":
        with SnapshotBuilder(one, cache_dir=cache) as builder:
            builder.at(first)
    else:
        build(one, db, incremental=False)
    write(repo.path, {"lone.go": "package shop\nfunc lone() int { return 2 }\n"})
    second = repo.commit("edit")
    followed, _parsed = _followed(monkeypatch)
    if how == "a review":
        with SnapshotBuilder(other, cache_dir=cache) as builder:
            builder.at(second)
        assert followed == ["lone.go"]
    else:
        build(one, db, incremental=True)
        assert followed == ["lone.go"]


@pytest.mark.parametrize("how", ["a build", "a question"])
def test_a_package_that_comes_into_a_vendor_folder_which_git_ignores_is_seen(tmp_path: Path, how: str) -> None:
    repo, late = Repo(tmp_path / "repo"), f"vendor/{TABLE}/a/a.go"
    write(repo.path, {path: text for path, text in VENDORED.items() if path != late} | {".gitignore": "vendor/\n.code-intel/\n"})
    repo.commit("shop")
    db, fresh = repo.path / ".code-intel" / "graph.db", tmp_path / "fresh" / "graph.db"
    build(repo.path, db, incremental=False)
    write(repo.path, {late: VENDORED[late]})
    if how == "a build":
        build(repo.path, db, incremental=True)
    else:
        up_to_date(db)
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(db, fresh)
    assert _painted(load(db)) == RED


def test_an_edit_back_and_forth_keeps_what_it_needs(tmp_path: Path) -> None:
    """What a file asked of interfaces from outside stands in the tables also after an update that did not follow it."""
    before, edit, _others = EDITS["a type that brings a method to an interface from outside"]
    write(tmp_path, {"go.mod": "module shop\n\ngo 1.24\n", "z/z.go": Z, **before})
    graph, _plugin = built(tmp_path)
    for files in ({"z/z.go": Z + "\nfunc More() {}\n"}, edit, before):
        write(tmp_path, files)
        graph, _plugin = built(tmp_path, graph, ChangedFileSet(modified=sorted(files)))
        assert_equal(graph, built(tmp_path)[0])


def test_all_of_them_at_once_through_a_build_and_a_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A build goes by the graph that is stored, which has one link for two names and keeps their places in it; a review by the one that it
    has in memory."""
    repo = Repo(tmp_path / "repo")
    for n in range(80):
        repo.write(f"py/m{n}.py", f"def f{n}():\n    return {n}\n")

    def put(i: int, files: Files) -> None:  # each a module of its own
        for path, text in files.items():
            if text is None:
                (repo.path / f"m{i:02}" / path).unlink()
            else:
                repo.write(f"m{i:02}/{path}", textwrap.dedent(text).lstrip().replace('"shop', f'"shop{i:02}'))

    twice = "package twice\nfunc run() { Alone(); Alone(); _ = Alone }\nfunc again(f func()) { Alone(); again(Alone); again(Alone) }\nfunc Alone() {}\n"
    wanted: set[str] = set()
    for i, (before, edit, others) in enumerate(EDITS.values()):
        put(i, {"go.mod": f"module shop{i:02}\n\ngo 1.24\n", "twice/a.go": twice, **before})
        wanted |= {f"m{i:02}/{path}" for path in (*others, *(path for path, text in edit.items() if text is not None))}
    first = repo.commit("before")
    updated, fresh = tmp_path / "updated" / "graph.db", tmp_path / "fresh" / "graph.db"
    build(repo.path, updated, incremental=False)
    for i, (_before, edit, _others) in enumerate(EDITS.values()):
        put(i, edit)
    second = repo.commit("after")

    followed: list[set[str]] = []
    trace = GoPlugin.trace_calls

    def noted(plugin: GoPlugin, graph: KnowledgeGraph, symtab: SymbolTable, ctx: RepoCtx) -> KnowledgeGraph:
        traced = trace(plugin, graph, symtab, ctx)
        followed.append(set(plugin.followed))
        return traced

    monkeypatch.setattr(GoPlugin, "trace_calls", noted)
    alone = {f"m{i:02}/twice/a.go" for i in range(len(EDITS))}  # nothing that was edited has to do with these
    said = build(repo.path, updated, incremental=True)
    assert "Incremental build complete" in said, said
    [by_build] = followed
    assert wanted <= by_build and not alone & by_build
    build(repo.path, fresh, incremental=False)
    assert alone <= followed[-1] and not stored_db_diff(updated, fresh)

    log: list[str] = []
    with SnapshotBuilder(repo.path, log=log.append) as builder:
        seed = builder.at(first)
        followed.clear()
        after = builder.at(second, seed=seed).graph
        assert f"Review graph refreshed from {first[:12]} to {second[:12]}" in log, log
        assert followed == [by_build]
        anew = builder.at(second).graph
    assert {n.id: vars(n) for n in after.iter_nodes()} == {n.id: vars(n) for n in anew.iter_nodes()}
    links, wanted_links = ([json.dumps(vars(e), sort_keys=True) for e in graph.iter_edges()] for graph in (after, anew))
    assert Counter(links) == Counter(wanted_links)
    of_go, wanted_of_go = ([link for link in some if '"language": "go"' in link] for some in (links, wanted_links))
    assert of_go and of_go == wanted_of_go, "a review shows the first callers of many"


Name = tuple[str, str]  # a package, and a name of it; "" for the package itself


class _Noted(dict):
    """A table that notes the names at which it is read."""

    def __init__(self, table: dict, names: set[Name], name_of: Callable[..., Name]) -> None:
        super().__init__(table)
        self.names, self.name_of = names, name_of

    def __getitem__(self, key):
        self.names.add(self.name_of(key))
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.names.add(self.name_of(key))
        return super().get(key, default)

    def __contains__(self, key: object) -> bool:
        self.names.add(self.name_of(key))
        return super().__contains__(key)


def _parsed(root: Path) -> tuple[KnowledgeGraph, GoPlugin]:
    graph, symtab, plugin, ctx = KnowledgeGraph(), SymbolTable(), GoPlugin(), RepoCtx("shop", root)
    for path in sorted(p.relative_to(root).as_posix() for p in root.rglob("*.go")):
        if plugin.owns(path):
            graph.add_node(Node(f"{path}:{Path(path).name}:File", Path(path).name, NodeKind.FILE, path))
    plugin.parse(graph, symtab, ctx)
    plugin.resolve_imports(graph, symtab, ctx)
    return graph, plugin


def reads_outside_the_rule(root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, Name]]:
    """Each file with a name at which following its calls read a table, and which the rule of go_tables.py does not lead to."""
    for path in _parsed(root)[1]._files:  # each by itself: what one has asked for is not read again for the next
        graph, plugin = _parsed(root)
        yield from ((path, name) for name in _read_outside(graph, plugin, path, monkeypatch))


def _read_outside(graph: KnowledgeGraph, plugin: GoPlugin, path: str, monkeypatch: pytest.MonkeyPatch) -> list[Name]:
    names: set[Name] = set()
    asked: list[tuple[GoType | None, str]] = []

    def of_node(node: str) -> Name:
        at, name, _kind = node.rsplit(":", 2)
        file = plugin._files.get(at)
        return (file.package.import_path if file is not None else at, go_tables.top(name))

    for home, package in plugin._packages.items():
        for table in go_tables._ENTRIES:
            setattr(package, table, _Noted(getattr(package, table), names, lambda key, home=home: (home, go_tables.top(key))))
    plugin._sigs, plugin.twins = _Noted(plugin._sigs, names, of_node), _Noted(plugin.twins, names, of_node)
    plugin._packages = _Noted(plugin._packages, names, lambda key: (key, ""))
    plugin._alias_keys = _Noted(plugin._alias_keys, names, lambda word: (word.rpartition(".")[0], word.rpartition(".")[2]))
    declared = plugin.members.declared
    plugin.members.declared = _Noted(declared, names, lambda key: (key[0], go_tables.top(key[1]) or key[2]))
    plugin._spelt.clear()  # what `parse` has worked out of aliases is asked for again
    plugin._made_of.clear()
    plugin._selected.clear()
    plugin._meant = {word: meant for word, meant in plugin._meant.items() if "|" in word}
    who_fits = plugin.dispatch_targets

    def by_no_name(recv: GoType | None, name: str) -> list[str]:
        """Which types have a method goes by no name: it is asked again in every update, see `Tables.asks` and `Tables.always`."""
        noted = set(names)
        asked.append((recv, name))
        found = who_fits(recv, name)
        names.intersection_update(noted)
        return found

    monkeypatch.setattr(plugin, "dispatch_targets", by_no_name)
    file = plugin._files[path]
    source = read_source(file.abs_path)
    go._CallWalker(plugin, file, source, graph, defaultdict(int)).run(parse_go(plugin._grammar, source).root_node)
    for recv, name in asked:
        by_name = isinstance(recv, TypeRef) and (recv.pkg, recv.name, name) in plugin._asks[path]
        kept = by_name or (isinstance(recv, InterfaceOf) and path in plugin._always)
        assert kept, f"{path} asked who has {name} of {recv}, and nobody will ask again"
    assert plugin._tables is not None
    homes, refers = go_tables.homes_of(file), plugin._tables.refers
    reached = {(home, word) for home in homes for word in ("", *go_tables._WORD.findall(source.decode()))}
    todo = [entry for entry in reached if entry in refers]
    while todo:
        for entry in refers.get(todo.pop(), ()):
            if entry not in reached:
                reached.add(entry)
                todo.append(entry)
    return sorted(names - reached)


@pytest.mark.parametrize("what", EDITS)
def test_no_table_is_read_at_a_name_that_the_rule_does_not_lead_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    """The day it is, an update can leave out a file: go_tables.py says why it never may."""
    before, edit, _others = EDITS[what]
    write(tmp_path, {"go.mod": "module shop\n\ngo 1.24\n", **before, **{path: text for path, text in edit.items() if text is not None}})
    assert not list(reads_outside_the_rule(tmp_path, monkeypatch))


def test_the_guard_sees_a_read_and_a_question_that_nobody_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before, _edit, _others = EDITS["a type that brings a method to an interface from outside"]
    write(tmp_path, {"go.mod": "module shop\n\ngo 1.24\n", **before})
    run = go._CallWalker.run

    def reads_more(walker: go._CallWalker, root: object) -> None:
        walker.p._packages["shop"].funcs.get("Unheard")
        run(walker, root)

    with monkeypatch.context() as patch:
        patch.setattr(go._CallWalker, "run", reads_more)
        assert list(reads_outside_the_rule(tmp_path, patch)) == [("a.go", ("shop", "Unheard")), ("b.go", ("shop", "Unheard"))]

    def asks_more(walker: go._CallWalker, root: object) -> None:
        run(walker, root)
        walker.p.dispatch_targets(TypeRef("io", "Writer"), "Write")

    with monkeypatch.context() as patch:
        patch.setattr(go._CallWalker, "run", asks_more)
        with pytest.raises(AssertionError, match="nobody will ask again"):  # though a.go has another question that is kept
            list(reads_outside_the_rule(tmp_path, patch))


_SAID = """
import hashlib, sys
from pathlib import Path
from code_intel.tests.test_go_update import built
for root in sorted(Path(sys.argv[1]).iterdir()):
    graph, _plugin = built(root)
    print(root.name, *(hashlib.sha256(repr(x).encode()).hexdigest() for x in (graph.kept, *([vars(y) for y in z] for z in (graph.iter_nodes(), graph.iter_edges())))))
"""


def test_what_is_kept_is_the_same_in_every_process(tmp_path: Path) -> None:
    """Python orders a set differently in each process: an update would follow files for nothing."""
    for i, (before, _edit, _others) in enumerate(EDITS.values()):
        write(tmp_path / f"{i:02}", {"go.mod": "module shop\n\ngo 1.24\n", **before})
    said = [
        subprocess.run(
            [sys.executable, "-P", "-c", _SAID, str(tmp_path)],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": os.pathsep.join(sys.path)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        for seed in ("1", "2")
    ]
    assert len(said[0]) == len(EDITS) and said[0] == said[1]
