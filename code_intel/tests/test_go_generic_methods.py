"""Methods with type parameters of their own, which Go has since 1.27 (Go spec, "Method declarations") and tree-sitter-go 0.25.0 does not read."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import RecordingGraph, link_module
from pipeline.languages.engine import Grammar
from pipeline.languages.go import SPEC
from pipeline.languages.go_parse import parse_go

pytest.importorskip("tree_sitter_go")

SHELF = """package shop

type Shelf struct{ items []any }

type Item struct{}

func (Item) Sell() {}

// Find looks for one.
func (s *Shelf) Find[K comparable, V any](key K, or V) V { s.count(); return or }

func (s *Shelf) count() int { return len(s.items) }

func after() { (&Shelf{}).count() }
"""


def _shop(tmp_path: Path, use: str, **files: str) -> RecordingGraph:
    return link_module(
        tmp_path,
        {"shelf.go": SHELF, "use.go": f"package shop\n\n{use}\n", **{f"{n}.go": f"package shop\n\n{t}\n" for n, t in files.items()}},
    )


def test_the_method_and_all_after_it_are_read(tmp_path: Path) -> None:
    graph = _shop(tmp_path, "")
    assert {"shelf.go:Shelf.Find:Method", "shelf.go:Shelf.count:Method", "shelf.go:after:Function"} <= {n.id for n in graph.iter_nodes()}
    assert graph.calls("shelf.go:Shelf.Find") == ["shelf.go:Shelf.count"] == graph.calls("shelf.go:after")
    node = graph.get_node("shelf.go:Shelf.Find:Method")
    assert (
        node is not None
        and (node.start_line, node.end_line) == (10, 10)
        and "Find[K comparable, V any](key K, or V) V" in (node.source or "")
    )


@pytest.mark.parametrize(
    "call",
    [
        's.Find("a", Item{}).Sell()',
        's.Find[string, Item]("a", Item{}).Sell()',
        's.Find[string]("a", Item{}).Sell()',
        "v := s.Find(1, Item{}); v.Sell()",
        "s.Find(1, []Item{})[0].Sell()",
    ],
)
def test_a_call_gives_the_callers_own_type_back(tmp_path: Path, call: str) -> None:
    assert _shop(tmp_path, f"func use(s *Shelf) {{ {call} }}").calls("use.go:use") in (
        ["shelf.go:Shelf.Find", "shelf.go:Item.Sell"],
        ["shelf.go:Item.Sell", "shelf.go:Shelf.Find"],
    )


ONE = "type Rack struct{ Shelf }\n\nfunc (s *Shelf) One[V any](or V) V { return or }\n\nfunc (s *Shelf) No[V any]() V { var v V; return v }"


@pytest.mark.parametrize(
    "use",
    [
        "func use(s *Shelf) { s.One[Item](Item{}).Sell() }",
        "func use(s *Shelf) { v := s.One[Item](Item{}); v.Sell() }",
        "var s Shelf\n\nfunc use() { s.One[Item](Item{}).Sell() }",
        "func use(r Rack) { r.One[Item](Item{}).Sell() }",
        "func use(s *Shelf) { defer s.One[Item](Item{}).Sell() }",
        "func use(s *Shelf) { s.One[[]Item](nil)[0].Sell() }",
        "func use(s *Shelf) { (s.One[Item])(Item{}).Sell() }",
        "func use(r struct{ s *Shelf }) { r.s.One[Item](Item{}).Sell() }",
    ],
)
def test_a_call_with_one_type_and_one_value_reads_as_a_conversion_but_is_none(tmp_path: Path, use: str) -> None:
    assert sorted(_shop(tmp_path, use, one=ONE).calls("use.go:use")) == ["one.go:Shelf.One", "shelf.go:Item.Sell"]


def test_a_method_of_a_type_is_called_with_its_receiver_first(tmp_path: Path) -> None:
    assert _shop(tmp_path, "func use(s *Shelf) { (*Shelf).No[Item](s).Sell() }", one=ONE).calls("use.go:use") == [
        "shelf.go:Item.Sell",
        "one.go:Shelf.No",
    ]


def test_a_conversion_to_a_generic_type_stays_one(tmp_path: Path) -> None:
    graph = _shop(tmp_path, "type List[T any] []T\n\nfunc use(a []Item) { List[Item](a)[0].Sell(); shelf.One[Item](a) }", one=ONE)
    assert graph.calls("use.go:use") == ["shelf.go:Item.Sell"]


def test_a_value_that_is_given_with_the_type_named_is_handed_over(tmp_path: Path) -> None:
    """`Item` is given where a `Seller` is asked for."""
    graph = _shop(
        tmp_path,
        "type Seller interface{ Sell() }\n\nfunc (s *Shelf) Put[S Seller](x S) { x.Sell() }\n\nfunc use(s *Shelf) { s.Put[Item](Item{}) }",
    )
    assert graph.calls("use.go:use") == ["use.go:Shelf.Put"]


def test_the_links_to_the_types_of_its_constraints_say_their_lines(tmp_path: Path) -> None:
    key = "type Key interface{ Get() string }\n\n\nfunc (s *Shelf) By[\n\tK Key,\n\tV interface{ Has(Item) }](key K) {}"
    graph = _shop(tmp_path, "", by=key)
    lines = {
        e.target_id: (e.metadata or {}).get("source_line") for e in graph.added if e.type == EdgeType.USES_TYPE and "By" in e.source_id
    }
    assert lines == {"by.go:Key:Interface": 7, "shelf.go:Item:Class": 8}


def test_a_name_may_have_the_letters_of_any_language(tmp_path: Path) -> None:
    graph = _shop(
        tmp_path, "func (s *Shelf) Größe[T any](x T) T { return x }\n\nfunc use(s *Shelf) { s.Größe(Item{}).Sell(); s.Größe[Item](Item{}) }"
    )
    assert sorted(set(graph.calls("use.go:use"))) == ["shelf.go:Item.Sell", "use.go:Shelf.Größe"]


def test_beside_the_type_parameters_of_the_receiver(tmp_path: Path) -> None:
    box = "type Box[T any] struct{ one T }\n\nfunc (b Box[E]) Map[R any](f func(E) R) R { return f(b.one) }\n\nfunc (b Box[E]) Get() E { return b.one }"
    graph = _shop(tmp_path, "func use(b Box[Item]) { b.Map(func(i Item) *Shelf { return nil }).count(); b.Get().Sell() }", box=box)
    assert sorted(graph.calls("use.go:use")) == ["box.go:Box.Get", "box.go:Box.Map", "shelf.go:Item.Sell", "shelf.go:Shelf.count"]


def test_its_type_parameter_is_no_type_of_the_package(tmp_path: Path) -> None:
    graph = _shop(tmp_path, "type V struct{}\n\ntype K struct{}")
    uses = {e.target_id for e in graph.added if e.type == EdgeType.USES_TYPE and e.source_id == "shelf.go:Shelf.Find:Method"}
    assert not {"use.go:V:Class", "use.go:K:Class"} & uses


def test_it_implements_no_method_of_an_interface(tmp_path: Path) -> None:
    """An interface has only methods without type parameters, and those it asks for."""
    graph = _shop(tmp_path, 'type Finder interface{ Find(key string, or Item) Item }\n\nfunc use(f Finder) { f.Find("a", Item{}) }')
    assert not [e for e in graph.added if e.type == EdgeType.IMPLEMENTS]


@pytest.mark.parametrize(
    "text",
    [
        "func (s *S) A[T any](x T) {}",
        "func (s S) A[K ~[]E, E interface{ ~int | ~string }](x K) (y E, err error) { return }",
        "func (S) A[\n\tK any, // the key\n\tV any,\n](k K, v V) {\n}",
        "func (s *S) /* ] */ A /* [ */ [T any] (x T) { _ = new(f(x)) }",
        "func ( s * S ) A[T [2]int](x T) {}\nfunc (s S) B[T any]() {}",
        "func use(make func(int) int) { make(3 - 1) }",
    ],
)
def test_every_position_stays(text: str) -> None:
    source = f"package p\n\ntype S struct{{}}\n\n{text}\n\nfunc last() {{}}\n".encode()
    root = parse_go(Grammar(SPEC), source).root_node
    last = root.named_children[-1]
    assert (
        not root.has_error
        and source[last.start_byte : last.end_byte] == b"func last() {}"
        and last.start_point[0] == source.count(b"\n") - 1
    )


@pytest.mark.parametrize(
    "text", ["func (s S) A[T any](x T {}", "func (s S) A[T any", "func (s S) A[](x int) {}", "x := func(a []int) { b[1](2) }"]
)
def test_what_does_not_compile_is_read_as_before(text: str) -> None:
    source = f"package p\n\n{text}\n".encode()
    assert parse_go(Grammar(SPEC), source).root_node.has_error == Grammar(SPEC).parse(source).root_node.has_error


def test_the_grammar_does_not_read_them_itself() -> None:
    """When this fails, tree-sitter-go does: `_own_type_parameters` and `own_type_parameters` in go_parse.py can go."""
    assert Grammar(SPEC).parse(b"package p\n\nfunc (s S) A[T any](x T) {}\n").root_node.has_error


def test_a_local_function_named_as_a_builtin_one_is_called(tmp_path: Path) -> None:
    graph = _shop(
        tmp_path,
        "func use() { var make func(n int) Item; make = func(n int) Item { return make(n - 1) }; make(3).Sell() }\n\nfunc next() { (&Shelf{}).count() }",
    )
    assert graph.calls("use.go:use") == ["shelf.go:Item.Sell"] and graph.calls("use.go:next") == ["shelf.go:Shelf.count"]
