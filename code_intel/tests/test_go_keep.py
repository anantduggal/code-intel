"""What an unchanged Go file declares is not read again by an update, and holds only as long as it means the same."""

from __future__ import annotations

import json
import shutil
import textwrap
from collections.abc import Sequence
from dataclasses import fields, replace
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.test_go_update import Files, assert_equal, built, write
from pipeline.fingerprint import ChangedFileSet
from pipeline.languages import go, go_tables
from pipeline.languages.engine import Grammar

pytest.importorskip("tree_sitter_go")

GO_MOD = "module shop\n\ngo 1.24\n"
SHOP = {
    "cart/cart.go": """
        package cart
        import "example.com/go-print"
        type Cart struct{ n int; lines []Line }
        type Line struct{ Price int }
        func New() *Cart { return &Cart{} }
        func (c *Cart) Total() int { print.Line(c.n); return c.n }
        """,
    "till/till.go": """
        package till
        import "shop/cart"
        type Till interface{ Total() int }
        var current = cart.New()
        func Sum() int { return current.Total() }
        func Any(t Till) int { return t.Total() }
        """,
    "other/other.go": "package other\nfunc Beside() int { type row struct{ n int }; return row{one()}.n }\nfunc one() int { return 1 }\n",
}


def edit(root: Path, before: KnowledgeGraph, files: Files) -> tuple[KnowledgeGraph, go.GoPlugin]:
    """Write the files and update; the update is compared with a build from nothing."""
    there = {path for path in files if (root / path).exists()}
    write(root, files)
    changed = ChangedFileSet(
        added=sorted(files.keys() - there),
        modified=sorted(p for p in there if files[p] is not None),
        removed=sorted(p for p in there if files[p] is None),
    )
    graph, plugin = built(root, before, changed)
    assert_equal(graph, built(root)[0])
    return graph, plugin


def parsed_in(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The first line of each text whose syntax tree is made from now on, whoever asks for one."""
    of_text: list[str] = []
    parse = Grammar.parse

    def noted(grammar: Grammar, source: bytes) -> object:
        if not source.startswith(b"package p;"):  # the value of one variable, for its type
            of_text.append(source.decode().splitlines()[0])
        return parse(grammar, source)

    monkeypatch.setattr(Grammar, "parse", noted)
    return of_text


def test_an_edit_in_a_body_reads_its_own_package_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also of the packages whose names nobody on this machine knows, which are learned from the files that use them."""
    write(tmp_path, {"go.mod": GO_MOD, **SHOP})
    first, _plugin = built(tmp_path)
    text = textwrap.dedent(SHOP["cart/cart.go"]).lstrip()
    write(tmp_path, {"cart/cart.go": text.replace("return c.n", "n := c.n; return n")})
    read = parsed_in(monkeypatch)
    _graph, plugin = built(tmp_path, first, ChangedFileSet(modified=["cart/cart.go"]))
    assert plugin.followed == ["cart/cart.go"]
    assert set(read) == {"package cart"}


LAMP = """package lamp

var Main = New()

var Spare *Lamp

type Lamp struct{ on bool; Parts []Part }

type Part struct{ Name string }

type Switch interface {
	On()
	Off() error
}

type Both interface {
	Switch
	Dim(by int)
}

type Old = Lamp

type Box[T any] struct{ In T }

func New() *Lamp {
	return &Lamp{}
}

func Wrap[T any](in T) Box[T] {
	return Box[T]{in}
}

func Rows() []struct {
	At *Lamp
} {
	return nil
}

func (l *Lamp) Shine() {}

func (l *Lamp) Make() Both { return nil }

func (b Box[T]) Out() T { return b.In }

func open() {}
"""
LAMP_WINDOWS = "package lamp\n\nfunc open() error {\n\treturn nil\n}\n\nfunc (l *Lamp) Glow() {}\n"
ROOM = """package shop

import "example.com/lamp"

type Room struct {
	in  *lamp.Lamp
	all lamp.Both
}

type Loud struct{ lamp.Switch }

func (Loud) On() {}

type mine struct{}

func (mine) Say() {}

func (r Room) Shine() {
	var plain lamp.Switch = Loud{}
	plain.On()
	lamp.Main.Shine()
	lamp.New().Make().On()
	r.all.On()
	lamp.Wrap(mine{}).Out().Say()
	for _, row := range lamp.Rows() {
		row.At.Make().On()
	}
}
"""


def compared_in(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The packages whose tables are written out for the comparison from now on."""
    paths: list[str] = []
    entries_of = go_tables._entries_of

    def noted(plugin: go.GoPlugin, path: str, package: go.GoPackage) -> tuple[dict[str, str], str]:
        paths.append(path)
        return entries_of(plugin, path, package)

    monkeypatch.setattr(go_tables, "_entries_of", noted)
    return paths


def test_only_the_tables_of_a_package_that_can_have_changed_are_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(tmp_path, {"go.mod": GO_MOD, **SHOP})
    graph, _plugin = built(tmp_path)
    compared = compared_in(monkeypatch)
    for more in ("// more\n", "func more() {}\n"):
        write(tmp_path, {"cart/cart.go": (tmp_path / "cart/cart.go").read_text() + more})
        graph, _plugin = built(tmp_path, graph, ChangedFileSet(modified=["cart/cart.go"]))
        assert compared == ["shop/cart"]
        compared.clear()


def test_an_alias_of_another_package_says_what_the_tables_of_this_one_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`use` and what is read of it stay as they are, but its method takes another type now."""
    alias = "package kit\n\ntype Now = Red\n\ntype Red struct{}\n\ntype Blue struct{}\n"
    use = 'package use\n\nimport "shop/kit"\n\ntype Lamp struct{}\n\nfunc (Lamp) Take(on kit.Now) {}\n\nfunc run(l Lamp) { l.Take(kit.Now{}) }\n'
    asks = 'package asks\n\nimport "shop/kit"\n\ntype Taker interface{ Take(on kit.Red) }\n\nfunc give(t Taker) { t.Take(kit.Red{}) }\n'
    write(tmp_path, {"go.mod": GO_MOD, "kit/kit.go": alias, "use/use.go": use, "asks/asks.go": asks, "z/z.go": Z})
    graph, _plugin = built(tmp_path)
    fits = [e for e in graph.iter_edges() if e.type == EdgeType.IMPLEMENTS and "Lamp" in e.source_id]
    assert fits
    compared = compared_in(monkeypatch)
    graph, _plugin = built_after(tmp_path, graph, {"kit/kit.go": alias.replace("Now = Red", "Now = Blue")})
    assert compared == ["shop/kit", "shop/use"]
    assert not [e for e in graph.iter_edges() if e.type == EdgeType.IMPLEMENTS and "Lamp" in e.source_id]
    assert_equal(graph, built(tmp_path)[0])


def built_after(root: Path, before: KnowledgeGraph, files: dict[str, str]) -> tuple[KnowledgeGraph, go.GoPlugin]:
    write(root, files)
    return built(root, before, ChangedFileSet(modified=sorted(files)))


def test_a_package_of_another_module_is_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(tmp_path / "mods", {"example.com/lamp@v1.2.0/lamp.go": LAMP, "example.com/lamp@v1.2.0/lamp_windows.go": LAMP_WINDOWS})
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "mods"))
    root = tmp_path / "shop"
    write(root, {"go.mod": GO_MOD + "\nrequire example.com/lamp v1.2.0\n", "a.go": ROOM})
    graph, _plugin = built(root)
    called = {e.target_id.split(":")[1] for e in graph.iter_edges() if e.type == EdgeType.CALLS and "Room.Shine" in e.source_id}
    assert "mine.Say" in called and "example.com/lamp.Switch.On" in called, "the other module is read at all"
    read = parsed_in(monkeypatch)
    for more in ("// more\n", "func more(r Room) { r.Shine() }\n"):
        write(root, {"a.go": (root / "a.go").read_text() + more})
        graph, _plugin = built(root, graph, ChangedFileSet(modified=["a.go"]))
        assert_equal(graph, built(root)[0])
        assert read.index("package shop") < read.index("package lamp"), "the first to read it is the build from nothing"
        read.clear()


HI = "package shop\nfunc Hi() string { return text() }\nfunc text() string { return `hi` }\n"
LINES = "package shop\ntype Line string\nfunc (l Line) Say() string { return string(l) }\nfunc use(l Line) string { return l.Say() }\n"
OPEN = "package shop\ntype Handle struct{ at int }\nfunc Open() Handle { return Handle{} }\nfunc (Handle) Close() {}\n"
USE = "package shop\nfunc use() { Open().Close() }\n"
Z = "package z\nfunc Alone() int { return beside() }\nfunc beside() int { return 1 }\n"

#: what: the project, and one edit after the other; each file that stays the same means something else after an edit of another one, or in another place
TRAPS: dict[str, tuple[Files, Sequence[Files]]] = {
    "the same text under a name for one system": (
        {"open.go": OPEN, "use.go": USE},
        [
            {"open.go": None, "open_windows.go": OPEN},
            {"open_linux.go": OPEN},
            {"open_windows.go": None, "open.go": OPEN, "open_linux.go": None},
        ],
    ),
    "the same text in another package": (
        {"a/open.go": OPEN, "a/use.go": USE, "b/use.go": USE},
        [{"a/open.go": None, "b/open.go": OPEN}, {"b/open.go": None, "a/open.go": OPEN}],
    ),
    "the same text as a test": (
        {"open.go": OPEN, "use.go": USE},
        [{"open.go": None, "open_test.go": OPEN}, {"open_test.go": None, "open.go": OPEN}],
    ),
    "a file beside it declares string": (
        {"lines.go": LINES, "hi.go": HI, "b.go": "package shop\n"},
        [
            {"b.go": "package shop\ntype string struct{ Handle }\ntype Handle struct{}\nfunc (Handle) Shut() {}\n"},
            {"b.go": "package shop\n"},
        ],
    ),
    "a dot import brings a name more": (
        {
            "kit/kit.go": "package kit\nfunc Open() {}\n",
            "a.go": 'package shop\nimport . "shop/kit"\ntype Box struct{ in Lamp }\nfunc use(b Box) { Open(); b.in.Shine() }\n',
        },
        [
            {"kit/kit.go": "package kit\nfunc Open() {}\ntype Lamp struct{}\nfunc (Lamp) Shine() {}\n"},
            {"b.go": "package shop\ntype Lamp struct{}\nfunc (Lamp) Shine() {}\n"},
            {"b.go": None, "kit/kit.go": "package kit\nfunc Open() {}\n"},
        ],
    ),
    "a package gets another name": (
        {
            "kit/kit.go": "package kit\ntype Lamp struct{}\nfunc (Lamp) Shine() {}\n",
            "a.go": 'package shop\nimport "shop/kit"\ntype Box struct{ in kit.Lamp }\nfunc use(b Box) { b.in.Shine() }\n',
        },
        [
            {"kit/kit.go": "package tool\ntype Lamp struct{}\nfunc (Lamp) Shine() {}\n"},
            {"kit/kit.go": "package kit\ntype Lamp struct{}\nfunc (Lamp) Shine() {}\n"},
        ],
    ),
    "a test package beside it": (
        {"a.go": OPEN, "a_test.go": 'package shop_test\nimport "shop"\nfunc use() { shop.Open().Close() }\n'},
        [
            {"a_test.go": "package shop\nfunc use() { Open().Close() }\n"},
            {"a_test.go": 'package shop_test\nimport "shop"\nfunc use() { shop.Open().Close() }\n'},
        ],
    ),
    "a folder has the name of the tests beside it": (  # `p_test` is the import path of both
        {
            "p/p.go": "package p\ntype First struct{}\nfunc (First) Run() {}\ntype Next struct{}\nfunc (Next) Run() {}\n",
            "p/types_test.go": 'package p_test\nimport "shop/p"\nfunc Get() p.First { return p.First{} }\n',
            "p/use_test.go": "package p_test\nfunc Use() { Get().Run() }\n",
            "p_test/util.go": "package helpers\nfunc Help() {}\n",
            "p_test_test/more.go": "package more\nfunc More() {}\n",
            "a.go": 'package shop\nimport "shop/p_test"\nfunc use() { helpers.Help() }\n',
        },
        [
            {"p/types_test.go": 'package p_test\nimport "shop/p"\nfunc Get() p.Next { return p.Next{} }\n'},
            {"p_test/util.go": "package helpers\nfunc Help() int { return 1 }\nfunc Get() int { return 1 }\n"},
            {"p_test/util.go": None},
            {"p_test/util.go": "package helpers\nfunc Help() {}\n", "p/types_test.go": None},
        ],
    ),
    "a folder of that name is read only when it is imported": (
        {
            "testdata/p/p.go": "package p\nfunc Open() {}\n",
            "testdata/p/p_test.go": "package p_test\nfunc Get() int { return 1 }\nfunc Use() { Get() }\n",
            "testdata/p_test/util.go": "package helpers\nfunc Help() {}\n",
            "a.go": 'package shop\nimport "shop/testdata/p"\nfunc use() { p.Open() }\n',
        },
        [
            {"a.go": 'package shop\nimport (\n"shop/testdata/p"\n"shop/testdata/p_test"\n)\nfunc use() { p.Open(); helpers.Help() }\n'},
            {"testdata/p_test/util.go": "package helpers\nfunc Help() {}\nfunc Get() string { return `` }\n"},
            {"testdata/p/p_test.go": "package p_test\nfunc Get() string { return `` }\nfunc Use() { Get() }\n"},
        ],
    ),
    "a folder of that name is read later, and has no package in common": (  # each is imported by the one before it
        {
            "a.go": 'package shop\nimport "shop/testdata/p"\nfunc use() { p.Use() }\n',
            "testdata/p/types.go": "package p\ntype First struct{}\nfunc (First) Run() {}\ntype Next struct{}\nfunc (Next) Run() {}\nfunc Get() First { return First{} }\n",
            "testdata/p/use.go": 'package p\nimport "shop/testdata/p_test"\nfunc Use() { helpers.Help(); Get().Run() }\n',
            "testdata/p_test/util.go": 'package helpers\nimport "shop/testdata/p_test_test"\nfunc Help() { more.More().Go() }\n',
            "testdata/p_test_test/more.go": "package more\ntype M struct{}\nfunc (M) Go() {}\ntype N struct{}\nfunc (N) Go() {}\nfunc More() M { return M{} }\n",
        },
        [
            {
                "testdata/p/types.go": "package p\ntype First struct{}\nfunc (First) Run() {}\ntype Next struct{}\nfunc (Next) Run() {}\nfunc Get() Next { return Next{} }\n"
            },
            {
                "testdata/p_test_test/more.go": "package more\ntype M struct{}\nfunc (M) Go() {}\ntype N struct{}\nfunc (N) Go() {}\nfunc More() N { return N{} }\n"
            },
            {"testdata/p_test/util.go": "package helpers\nfunc Help() {}\n"},
        ],
    ),
    "a second program in the folder": (
        {
            "cmd/a.go": "package main\ntype row struct{}\nfunc (row) Say() {}\nfunc main() { help().Say() }\n",
            "cmd/b.go": "package main\nfunc help() row { return row{} }\n",
            "cmd/c.go": "package main\nfunc other() {}\n",
        },
        [{"cmd/c.go": "package main\nfunc main() { help() }\n"}, {"cmd/c.go": "package main\nfunc other() {}\n"}],
    ),
    "an error in the text comes and goes": (
        {"open.go": OPEN, "use.go": USE},
        [{"open.go": OPEN.replace("struct{ at int }", "struct{ at int ")}, {"open.go": OPEN}],
    ),
    "a folder that nobody imports is imported": (
        {"testdata/kit/kit.go": "package kit\nfunc Open() {}\n", "a.go": "package shop\nfunc use() {}\n"},
        [{"a.go": 'package shop\nimport "shop/testdata/kit"\nfunc use() { kit.Open() }\n'}, {"a.go": "package shop\nfunc use() {}\n"}],
    ),
    "a file is marked as made by a program": (
        {"open.go": OPEN, "use.go": USE},
        [{"open.go": "// Code generated by hand. DO NOT EDIT.\n\n" + OPEN}, {"open.go": OPEN}],
    ),
}


@pytest.mark.parametrize("what", TRAPS)
def test_what_a_file_said_holds_only_as_long_as_it_means_the_same(tmp_path: Path, what: str) -> None:
    """Each update goes on from the one before it, so what was kept over it is asked, too; the last one from what no edit of it touched."""
    before, edits = TRAPS[what]
    write(tmp_path, {"go.mod": GO_MOD, "z/z.go": Z, **before})
    graph, _plugin = built(tmp_path)
    for files in edits:
        graph, _plugin = edit(tmp_path, graph, files)
        graph, plugin = edit(tmp_path, graph, {"z/z.go": (tmp_path / "z/z.go").read_text() + "// more\n"})
        assert plugin.followed == ["z/z.go"]


def test_another_version_reads_every_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(tmp_path, {"go.mod": GO_MOD, **SHOP})
    first, _plugin = built(tmp_path)
    monkeypatch.setattr(go, "VERSION", go_tables.VERSION + 1)
    read = parsed_in(monkeypatch)
    write(tmp_path, {"other/other.go": SHOP["other/other.go"] + "// more\n"})
    built(tmp_path, first, ChangedFileSet(modified=["other/other.go"]))
    assert set(read) == {"package cart", "package till", "package other"}


ITEM = go.Item("a/a.go", Path("/one/a/a.go"), b"package a\n", "shop/a", 2)
#: each input of the key alone, as it may change
INPUTS: dict[str, tuple[go.Item, dict[str, set[str]]]] = {
    "path": (replace(ITEM, path="a/b.go"), {}),
    "text": (replace(ITEM, source=b"package a \n"), {}),
    "import path": (replace(ITEM, ipath="mall/a"), {}),
    "rank": (replace(ITEM, rank=1), {}),
    "build condition": (replace(ITEM, condition="(windows)"), {}),
    "release": (replace(ITEM, release=24), {}),
    "generated": (replace(ITEM, generated=True), {}),
    "of another module": (replace(ITEM, own=False), {}),
    "a hidden builtin": (ITEM, {"shop/a": {"string"}}),
}


@pytest.mark.parametrize("what", INPUTS)
def test_each_input_alone_makes_another_key(what: str) -> None:
    item, hides = INPUTS[what]
    assert go.key_of([item], hides) != go.key_of([ITEM], {})
    assert {f.name for f in fields(go.Item)} == {
        "path",
        "abs_path",
        "source",
        "ipath",
        "rank",
        "generated",
        "condition",
        "release",
        "own",
    }, "one more?"


def test_the_key_leaves_out_where_the_project_stands_and_no_order_of_a_set() -> None:
    elsewhere = replace(ITEM, abs_path=Path("/two/a/a.go"))
    assert go.key_of([elsewhere], {"shop/a": {"string", "int"}}) == go.key_of([ITEM], {"shop/a": {"int", "string"}})


KIT = "package kit\nfunc Open() {}\ntype Lamp struct{}\nfunc (Lamp) Shine() {}\n"
DOTTED = 'package shop\nimport . "example.com/kit"\ntype Box struct{ in Lamp; at Unheard }\nfunc use(b Box) { Open(); b.in.Shine() }\n'


def test_a_module_with_the_same_names_moves_into_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dot import brings the same names from both, but from outside there may be others that are not known."""
    write(tmp_path / "mods", {"example.com/kit@v1.0.0/kit.go": KIT})
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "mods"))
    root = tmp_path / "shop"
    write(root, {"go.mod": GO_MOD + "\nrequire example.com/kit v1.0.0\n", "a.go": DOTTED, "z/z.go": Z})
    graph, _plugin = built(root)
    edit(root, graph, {"kit/go.mod": "module example.com/kit\n", "kit/kit.go": KIT})


def test_the_module_gets_another_name(tmp_path: Path) -> None:
    """The door gives nothing where go.mod has changed; a graph that is given all the same must not mislead."""
    write(tmp_path, {"go.mod": GO_MOD, **SHOP})
    graph, _plugin = built(tmp_path)
    edit(tmp_path, graph, {"go.mod": GO_MOD.replace("module shop", "module mall"), "z/z.go": Z})


def test_another_checkout_of_the_same_state(tmp_path: Path) -> None:
    """What is kept says nothing of the folder in which the project stands: files are followed in the one that is asked about."""
    one, two = tmp_path / "one", tmp_path / "two"
    for root in (one, two):
        write(root, {"go.mod": GO_MOD, **SHOP})
    graph, _plugin = built(one)
    shutil.rmtree(one)
    after, _plugin = edit(
        two, graph, {"cart/cart.go": textwrap.dedent(SHOP["cart/cart.go"]).lstrip() + "func (c *Cart) More() int { return c.Total() }\n"}
    )
    assert str(one) not in json.dumps(after.kept)


def test_folders_beside_and_inside_each_other_keep_the_order_of_the_files(tmp_path: Path) -> None:
    files = {
        path: f"package {Path(path).parent.name or 'shop'}\ntype T struct{{}}\nfunc (T) Run() {{}}\n"
        for path in ("a/a.go", "a/b/b.go", "a/z.go", "b/b.go")
    }
    files["a/z.go"] = "package a\nfunc Z() { T{}.Run() }\n"
    write(tmp_path, {"go.mod": GO_MOD, **files})
    graph, _plugin = built(tmp_path)
    graph, _plugin = edit(tmp_path, graph, {"a/b/b.go": files["a/b/b.go"] + "func B() {}\n"})
    symbols = [n.file_path for n in graph.iter_nodes() if n.kind != NodeKind.FILE and not n.file_path.startswith("<")]
    assert list(dict.fromkeys(symbols)) == ["a/a.go", "a/b/b.go", "a/z.go", "b/b.go"]
