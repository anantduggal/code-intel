"""Go: the type of an expression is read in full, so a call links whatever its receiver came through."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.go_fixture import link_module
from pipeline.languages.go_types import unquoted

pytest.importorskip("tree_sitter_go")

SHOP = """
    package shop

    type Cart struct{ Items Items; Prices map[Key]*Item; Next func() *Cart }
    func (c *Cart) Add() {}
    func (c *Cart) First() *Item { return nil }

    type Item struct{}
    func (i *Item) Name() string { return "" }

    type Items []*Item
    func (i Items) Len() int { return 0 }

    type Key string
    func (k Key) Text() string { return "" }

    type Config interface{ Cart() *Cart }
    type Maker func(n int) (*Cart, error)

    type Options struct {
        Config func() (Config, error)
        Make   Maker
        Chain  func() func() *Item
        Anon   struct{ Cart *Cart; More []Cart }
        Feed   chan *Item
        Grid   [][]Item
    }

    func Pair() (*Cart, *Item, error) { return nil, nil, nil }
    func All() []*Item { return nil }

    var Load = func() *Cart { return nil }
    var One, Two, _ = Pair()
"""


def _calls(tmp_path: Path, body: str, params: str = "o *shop.Options, c *shop.Cart") -> list[str]:
    source = f'package app\nimport "shop/shop"\nfunc f({params}) {{\n{body}\n}}\n'
    calls = link_module(tmp_path, {"shop/shop.go": SHOP, "a.go": source}).calls("a.go:f")
    return [c.removeprefix("shop/shop.go:") for c in calls]


@pytest.mark.parametrize(
    "body, expected",
    [
        # a function kept in a field, a variable or a parameter
        ("cfg, err := o.Config(); cart := cfg.Cart(); cart.Add()", ["Config.Cart", "Cart.Add"]),
        ("cart, _ := o.Make(1); cart.Add()", ["Cart.Add"]),
        ("o.Chain()().Name()", ["Item.Name"]),
        ("shop.Load().Add()", ["Cart.Add"]),
        ("load := shop.Load; load().Add()", ["Cart.Add"]),
        ("get := func() (int, *shop.Item) { return 0, nil }; _, i := get(); i.Name()", ["Item.Name"]),
        ("next := c.First; next().Name()", ["Item.Name"]),  # a method value
        ("c.Next().Next().Add()", ["Cart.Add"]),
        # every result of a call
        ("a, b, _ := shop.Pair(); a.Add(); b.Name()", ["Pair", "Cart.Add", "Item.Name"]),
        ("var a, b, e = shop.Pair(); b.Name()", ["Pair", "Item.Name"]),
        ("shop.One.Add(); shop.Two.Name()", ["Cart.Add", "Item.Name"]),
        # what a collection holds
        ("shop.All()[0].Name()", ["Item.Name", "All"]),
        ("for _, i := range shop.All() { i.Name() }", ["All", "Item.Name"]),
        ("all := shop.All(); all[1:][0].Name()", ["All", "Item.Name"]),
        ("c.Items.Len(); c.Items[0].Name()", ["Items.Len", "Item.Name"]),
        ("for _, i := range c.Items { i.Name() }", ["Item.Name"]),
        ("for k, v := range c.Prices { k.Text(); v.Name() }", ["Key.Text", "Item.Name"]),
        ("for i := range o.Feed { i.Name() }", ["Item.Name"]),
        ("i := <-o.Feed; i.Name(); (<-o.Feed).Name()", ["Item.Name", "Item.Name"]),
        ("o.Grid[0][1].Name()", ["Item.Name"]),
        ("for _, row := range o.Grid { for _, i := range row { i.Name() } }", ["Item.Name"]),
        ('m := make(map[string]shop.Cart); x := m[""]; x.Add()', ["Cart.Add"]),
        ("xs := make(shop.Items, 1); xs[0].Name()", ["Item.Name"]),
        ("xs := append(shop.All(), nil); xs[0].Name()", ["All", "Item.Name"]),
        ("xs := [...]shop.Item{{}}; xs[0].Name()", ["Item.Name"]),
        ("xs := []shop.Item(nil); xs[0].Name()", ["Item.Name"]),
        # a struct without a name
        ("o.Anon.Cart.Add(); o.Anon.More[0].Add()", ["Cart.Add", "Cart.Add"]),
        ("for _, tt := range []struct{ name string; cart *shop.Cart }{{}} { tt.cart.Add() }", ["Cart.Add"]),
        ("var s struct{ *shop.Cart }; s.Add(); s.Cart.Add()", ["Cart.Add", "Cart.Add"]),
        ("type row struct{ cart shop.Cart }; rows := []row{}; rows[0].cart.Add()", ["Cart.Add"]),
    ],
)
def test_a_call_links_through_the_type_of_its_receiver(tmp_path: Path, body: str, expected: list[str]) -> None:
    assert _calls(tmp_path, body) == expected


@pytest.mark.parametrize(
    "body, params",
    [
        ("n, x := g(); x.Add()", "g func() (*shop.Cart, int)"),  # the second result, not the first
        ("for i := range c.Items { i.Name() }", "c *shop.Cart"),  # an index
        ("c, ok := m[0]; ok.Add()", "m []*shop.Cart"),
        ("c.Add()", "c []*shop.Cart"),  # the list, not what it holds
        ("c.Add()", "c func() *shop.Cart"),
    ],
)
def test_no_link_through_a_type_that_has_no_such_method(tmp_path: Path, body: str, params: str) -> None:
    assert _calls(tmp_path, body, params) == []


def test_the_shallowest_member_is_meant(tmp_path: Path) -> None:
    source = """
        package app
        type A struct{ B; C }
        type B struct{ D }
        type C struct{}
        type D struct{}
        func (C) Run() {}
        func (D) Run() {}
        type E struct{ Run func() ; C }
        func f(a A, e E) { a.Run(); e.Run() }
    """
    assert link_module(tmp_path, {"a.go": source}).calls("a.go:f") == ["a.go:C.Run"]


def test_a_functions_own_type_hides_the_packages(tmp_path: Path) -> None:
    source = """
        package app
        type T struct{ x X }
        type X struct{}
        func (X) Run() {}
        type Y struct{}
        func (Y) Run() {}
        func f() {
            type T struct{ x Y }
            var t T
            t.x.Run()
        }
        func g(t T) { t.x.Run() }
    """
    graph = link_module(tmp_path, {"a.go": source})
    assert (graph.calls("a.go:f"), graph.calls("a.go:g")) == (["a.go:Y.Run"], ["a.go:X.Run"])


def test_a_packages_own_function_hides_a_builtin(tmp_path: Path) -> None:
    source = 'package app\nfunc clear() {}\nfunc max(a int) *T { return nil }\ntype T struct{}\nfunc (*T) Run() {}\nfunc f() { clear(); max(1).Run(); _ = len("") }\n'
    assert link_module(tmp_path, {"a.go": source}).calls("a.go:f") == ["a.go:clear", "a.go:T.Run", "a.go:max"]


@pytest.mark.parametrize(
    ("raw", "written", "same"),
    [
        ('`db:"é"`', r'"db:\"\xc3\xa9\""', True),  # a byte each
        ('`db:"é"`', r'"db:\"\303\251\""', True),
        ('`db:"é"`', r'"db:\"\u00e9\""', True),  # a character
        ('`db:"é"`', r'"db:\"\U000000e9\""', True),
        ('`db:"é"`', '"db:\\"é\\""', True),
        ('`db:"é"`', r'"db:\"\xe9\""', False),
        ("`id`", r'"\x69d"', True),
        ("`id`", r'"\\x69d"', False),
        ("`a\tb`", r'"a\tb"', True),
        ("`a\r\nb`", r'"a\nb"', True),  # a carriage return does not count
        ("``", '""', True),
    ],
)
def test_a_string_says_its_bytes(raw: str, written: str, same: bool) -> None:
    """Go spec, "String literals"; two structs are one type only if the tags of their fields are the same."""
    assert (unquoted(raw) == unquoted(written)) is same
