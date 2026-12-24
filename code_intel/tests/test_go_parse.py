"""`new` with a value, which Go has since 1.26 (Go spec, "Allocation") and the grammar not yet."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module
from pipeline.languages import go_parse
from pipeline.languages.engine import Grammar
from pipeline.languages.go import SPEC
from pipeline.languages.go_parse import declarations, parse_go

if TYPE_CHECKING:
    from tree_sitter import Node

pytest.importorskip("tree_sitter_go")

ODD = [
    f"package p\n\nfunc {name} {result} {{\n\tx := T{{\n\t}}\n\t_ = '}}'\n\treturn // }}\n}}\n\ntype After struct{{ A int }}\n".encode()
    for name in ("F()", "(t *T) F(a, b int)", "F(\n\ta int,\n)", "F[T any, P interface{ *T }](p P)", "F(f func() struct{ A int })")
    for result in (
        "",
        "error",
        "(n int, err error)",
        "struct {\n\tA int\n}",
        "[]struct /* { */ {\n\tA int // }\n}",
        "interface { // {\n\tClose()\n}",
        "func() struct {\n\tA int\n}",
        "map[string]struct {\n\tA struct {\n\t\tB int\n\t}\n}",
    )
]


def _declared(root: Node) -> list[tuple]:
    """All that a file declares, with its place: everything but the inside of blocks."""
    out, todo = [], [root]
    while todo:
        node = todo.pop()
        out.append((node.type, node.start_byte, node.end_byte))
        if node.type != "block":
            todo += node.named_children
    return out


LIB = "package lib\nvar Default = Cart{}\ntype Key struct{}\nfunc (Key) From(n int) *Cart { return nil }\ntype Cart struct{}\nfunc (*Cart) Save() {}\nfunc Make() Cart { return Cart{} }\n"


@pytest.mark.parametrize(
    "body, calls",
    [
        ("v := new(k.From(1)); v.Save()", ["Key.From", "Cart.Save"]),
        ("v := new(lib.Make()); v.Save()", ["Make", "Cart.Save"]),
        ("_ = pair{new(k.From(1)), new(k.From(2))}", ["Key.From", "Key.From"]),
        ("v := new(id(k.From(1))); v.Save()", ["id", "Key.From", "Cart.Save"]),
        ("v := new(lib.Cart{}); v.Save()", ["Cart.Save"]),
        ("v := new(lib.Cart); v.Save(); _ = new([]int); _ = new(map[string]int)", ["Cart.Save"]),
        ("v := new(lib.Cart); w := new(k.From(1)); v.Save(); w.Save()", ["Key.From", "Cart.Save", "Cart.Save"]),
        ("c := lib.Make(); v := new(c); v.Save()", ["Make", "Cart.Save"]),
        ("_ = new(3); k.From(1)", ["Key.From"]),
        ("v := new(b.item); v.Save()", ["Cart.Save"]),
        ("v := new(s[i]); v.Save()", ["Cart.Save"]),
        ("v := new(own); v.Save()", ["Cart.Save"]),
        ("v := new(lib.Default); v.Save()", ["Cart.Save"]),
        ("v := new(*p); v.Save()", ["Cart.Save"]),
        ("v := new(one[lib.Cart]); v.x.Save()", ["Cart.Save"]),
        ('_ = new(")" + text(k.From(1))) // )', ["text", "Key.From"]),
    ],
)
def test_the_calls_inside_new(tmp_path: Path, body: str, calls: list[str]) -> None:
    app = f"""
        package app
        import "shop/lib"
        type pair struct {{ a, b any }}
        type one[T any] struct {{ x T }}
        type box struct {{ item lib.Cart }}
        var own = lib.Default
        func id[T any](t T) T {{ return t }}
        func text(any) string {{ return "" }}
        func f(k lib.Key, b box, s []lib.Cart, i int, p *lib.Cart) {{ {body}
        }}
    """
    graph = link_module(tmp_path, {"lib/lib.go": LIB, "a.go": app})
    assert sorted(t.split(":", 1)[1] for t in graph.calls("a.go:f")) == sorted(calls)


def test_a_function_named_in_new_is_used(tmp_path: Path) -> None:
    app = 'package app\nimport "shop/lib"\nfunc own() {}\nfunc f() { _ = new(lib.Make); _ = new(own); _ = new(lib.Cart) }\n'
    graph = link_module(tmp_path, {"lib/lib.go": LIB, "a.go": app})
    used = [e.target_id for e in graph.added if e.type == EdgeType.REFERENCES]
    assert used == ["lib/lib.go:Make:Function", "a.go:own:Function"]


def test_a_file_with_another_error_is_read_as_before() -> None:
    grammar = Grammar(SPEC)
    for source in (b"package p\nfunc f() { v := new(T); v. }\n", b"package p\nvar x = new(T)\n"):
        assert str(parse_go(grammar, source).root_node) == str(grammar.parse(source).root_node)


def test_new_in_a_comment_or_a_string_is_not_looked_at(monkeypatch: pytest.MonkeyPatch) -> None:
    """In bytes tried, not in seconds: each such `new` used to be read to the end of the file."""
    tried: list[bytes] = []
    monkeypatch.setattr(go_parse, "_fails", lambda _grammar, expression: tried.append(expression) or expression.startswith(b"new"))
    source = b"package p\n" + b"// new(x\n" * 1000 + b'var s = "new("\nvar a = new(new(1 + 2))\nvar b = (new(3 + /* ) */ 4))\n'
    parse_go(Grammar(SPEC), source)
    assert [t for t in tried if t.startswith(b"new")] == [b"new(1 + 2)", b"new(_ew(1 + 2))", b"new(3 + /* ) */ 4)"]


def test_a_file_is_read_without_what_says_nothing_about_types() -> None:
    source = b"""package p

const (
	// E is a number
	E   = 0x1f
	OLD = "a"
)

const (
	Read Mode = 1 << iota
	Write
)

func Long(
	a int,
) (Row, error) {
	return Row{}, nil
}

func (t *Table[V]) Get(key string) (V, bool) {
	if true {
		return t.v, true
	}
	return t.v, false
}

func Short() int { return 1 }

type Row struct {
	A int
}
"""
    short = _read(source, own=False)
    assert b"return Row" not in short and b"t.v" not in short and b"0x1f" not in short
    said = b" ".join(short.split())
    for kept in (b"Read Mode", b"Write )", b") (Row, error) { }", b"Get(key string) (V, bool) { }", b"func Short() int", b"A int"):
        assert kept in said
    assert b"0x1f" in _read(source, own=True), "the project's own names may hide others"


def _read(source: bytes, *, own: bool) -> bytes:
    """What is read of a file; all that is left stands where it stood."""
    root = declarations(Grammar(SPEC), source, own=own).root_node
    short = root.text or b""
    assert (root.start_byte, len(short)) == (0, len(source)) and not root.has_error
    assert all(a == b or b in b" \n" for a, b in zip(source, short, strict=True)) and short.count(b"\n") == source.count(b"\n")
    return short


@pytest.mark.parametrize(
    ("source", "gone", "stays"),
    [
        ("func F() string {\n\treturn `\n}\n`\n}\n", ["return `"], []),  # a string that looks like the end of the body
        ("func F() {\n\t/*\n}\n*/\n\twork()\n}\n", ["work"], []),
        ("/* for example\nfunc main() {\n*/\ntype T struct {\n\tA int\n}\n/* so */\n", [], ["type T struct", "A int"]),
        ("func rows() []struct {\n\tName string\n} {\n\treturn nil\n}\n", [], ["Name string"]),
        ("func each() map[string]interface {\n\tClose() error\n} {\n\treturn nil\n}\n", [], ["Close() error"]),
        # the braces of a result that is written out hold its fields, however the line is spelled
        ("func rows() []struct /* DB result */ {\n\tName string\n} {\n\treturn nil\n}\n", [], ["Name string"]),
        ("func rows() []struct { // row: {\n\tName string\n} {\n\treturn nil\n}\n", [], ["Name string"]),
        ("func rows() []struct { // rows\n\tName string\n} {\n\treturn nil\n}\n", [], ["Name string"]),
        ("func rows(\n\ta int,\n) struct {\n\tName string\n} {\n\treturn x\n}\n", [], ["Name string"]),
        ("func each() interface /* x */ {\n\tClose() error\n} {\n\treturn nil\n}\n", [], ["Close() error"]),
        ("func rows() []struct{ Name string } {\n\treturn nil\n}\n", ["return nil"], ["Name string"]),
        ("func F() { // see {\n\twork()\n}\n", ["work"], ["// see {"]),
        # not as gofmt sets it: the brace at the beginning of a line is not that of the body
        ("func F() {\n\twork() }\nvar Spare = T{\n}\n", [], ["var Spare = T{"]),
        ("func F() {\n\twork() }\nfunc Lost() {\n}\n", [], ["func Lost() {"]),
        ("func F() {\nif x {\n}\nwork()\n}\ntype T struct{ A int }\n", [], ["type T struct{ A int }"]),
        ("func F() { x := `{\n}\n`; work(x) }\nvar Spare = 1\n", [], ["var Spare = 1"]),
        ("func F() { /* {\n*/ work() }\nfunc Kept() {\n}\n/* */\n", [], ["func Kept() {"]),
        ('func F(x any) {\n\tswitch x.(type) {\n\t}\n\t_ = "type T int" // type\n\tvar _ interface{}\n}\n', ["switch"], []),
    ],
)
@pytest.mark.parametrize("own", [True, False])
def test_only_the_body_of_a_function_is_left_out(source: str, gone: list[str], stays: list[str], own: bool) -> None:
    short = _read(f"package p\n\n{source}\nfunc G() Row {{\n\treturn Row{{}}\n}}\n".encode(), own=own).decode()
    assert not [each for each in (*gone, "Row{}") if each in short]
    assert not [each for each in (*stays, "func G() Row {") if each not in short]


@pytest.mark.parametrize("body", ["type row struct{ a int }", "x := y.(interface{ Close() })", "var x interface {\n\t\tClose()\n\t}"])
def test_a_body_that_declares_a_type_is_read_in_the_project_alone(body: str) -> None:
    source = f"package p\n\nfunc F() {{\n\t{body}\n}}\n".encode()
    assert body.encode() in _read(source, own=True) and body.encode() not in _read(source, own=False)


@pytest.mark.parametrize("own", [True, False])
def test_what_is_left_out_changes_nothing_that_is_declared(own: bool) -> None:
    """The judge is the tree of the whole file, on Go's own way to write each thing and on others."""
    for source in ODD:
        whole, short = (
            _declared(root) for root in (parse_go(Grammar(SPEC), source).root_node, declarations(Grammar(SPEC), source, own=own).root_node)
        )
        assert short == whole, source.decode()


def test_a_file_that_cannot_be_read_so_is_read_whole() -> None:
    source = b"package p\n\nfunc F() {\n\tv := new(1)\n\t_ = v\n}\n\nfunc G( {\n"
    assert b"v := " in (declarations(Grammar(SPEC), source, own=True).root_node.text or b"")


#: Text that ends a body, or a file, somewhere else than it seems.
ENDS = {
    "a string with a brace on a line of its own": ("func f() {\n\ts := `\n}\n`\n\tuse(s)\n}\n", ["\ts := `\n}\n`\n\tuse(s)\n"]),
    "a comment with one": ("func f() {\n\t/*\n}\n*/\n\tuse()\n}\n", ["\t/*\n}\n*/\n\tuse()\n"]),
    "a quote in a rune": ("func f() {\n\tuse('\"', '`', '\\'')\n}\nfunc g() {\n\tuse()\n}\n", ["\tuse('\"', '`', '\\'')\n", "\tuse()\n"]),
    "a function in a string": ("var s = `\nfunc f() {\n\tuse()\n}\n`\nfunc g() {\n\tuse()\n}\n", ["\tuse()\n"]),
    "a long signature": ("func f(\n\ta int,\n) {\n\tuse(a)\n}\n", ["\tuse(a)\n"]),
    "nothing in it": ("func f() {\n}\nfunc g() {\n\n}\nfunc h() {\n\tuse()\n}\n", ["\n", "\tuse()\n"]),
    "no line end after the last brace": ("func f() {\n\tuse()\n}", ["\tuse()\n"]),
    "one that never ends": ("func f() {\n\tuse()\n", []),
}


@pytest.mark.parametrize(("text", "bodies"), ENDS.values(), ids=ENDS)
def test_a_body_ends_where_its_function_does(text: str, bodies: list[str]) -> None:
    found = [m["block"].decode() for m in go_parse._MAY_GO.finditer(f"package shop\n{text}".encode()) if m["block"]]
    assert found == bodies


def test_what_stands_behind_the_last_function_is_passed_over_once() -> None:
    """A search that starts again at each letter of it would take hours for this file."""
    source = b"package shop\nfunc f() {\n\tuse()\n}\n" + b"var x = 1 // the same again\n" * 40_000
    assert [m["block"] for m in go_parse._MAY_GO.finditer(source) if m["block"]] == [b"\tuse()\n"]
