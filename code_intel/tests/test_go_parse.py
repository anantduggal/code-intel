"""`new` with a value, which Go has since 1.26 (Go spec, "Allocation") and the grammar not yet."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module
from pipeline.languages import go_parse
from pipeline.languages.engine import Grammar
from pipeline.languages.go import SPEC
from pipeline.languages.go_parse import declarations, parse_go

pytest.importorskip("tree_sitter_go")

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
    grammar = Grammar(SPEC)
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
    short = declarations(grammar, source)
    assert b"return Row" not in short and b"t.v" not in short and b"0x1f" not in short
    for kept in (b"Read Mode", b"\tWrite\n", b") (Row, error) {}", b"Get(key string) (V, bool) {}", b"func Short() int", b"\tA int"):
        assert kept in short
    text = b"package p\n\nfunc F() string {\n\treturn `\n}\n`\n}\n\nfunc G() Row {\n\treturn Row{}\n}\n"
    assert declarations(grammar, text) == text  # a string that looks like the end of the body: the whole file
