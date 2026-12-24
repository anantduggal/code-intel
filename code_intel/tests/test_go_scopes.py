"""A Go name means what the innermost block that declares it says: no call links through another block's variable."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")

TYPES = """
    package shop

    import "os"

    type Cart struct{ next *Order }
    func (c *Cart) Close() {}
    func (c *Cart) Next() *Order { return c.next }

    type Order struct{}
    func (o *Order) Close() {}

    func open() (*Order, error) { return nil, nil }
    func each(f func()) { f() }
    func ship() {}

    func use(c *Cart, any interface{}, orders []*Order, ch chan int) {
        _ = os.Args
        BODY
    }
"""


def _calls(tmp_path: Path, body: str) -> list[str]:
    """What ``use`` calls, with ``open`` and ``each`` left out."""
    calls = link_module(tmp_path, {"a.go": textwrap.dedent(TYPES).replace("BODY", body)}).calls("a.go:use")
    return [c.removeprefix("a.go:") for c in calls if c not in ("a.go:open", "a.go:each")]


@pytest.mark.parametrize(
    "body, expected",
    [
        # the inner variable ends with its block
        ("if true { c := &Order{}; _ = c }\n c.Close()", ["Cart.Close"]),
        ("{ c := &Order{}; c.Close() }\n c.Close()", ["Order.Close", "Cart.Close"]),
        ("for _, c := range orders { c.Close() }\n c.Close()", ["Order.Close", "Cart.Close"]),
        ("if c, err := open(); err == nil { c.Close() } else {\n c.Close() }\n c.Close()", ["Order.Close", "Order.Close", "Cart.Close"]),
        ("switch c := (&Order{}); { case true: c.Close() }\n c.Close()", ["Order.Close", "Cart.Close"]),
        ("switch { case true: c := &Order{}; c.Close()\n default: c.Close() }", ["Order.Close", "Cart.Close"]),
        ("each(func() { c := &Order{}; c.Close() })\n c.Close()", ["Order.Close", "Cart.Close"]),
        # a variable of unknown type hides the outer one: no link, rather than the outer variable's
        ('if c, err := os.Open("x"); err == nil { c.Close() }', []),
        ("for c := range ch { c.Close() }", []),
        ("select { case c := <-ch: c.Close() }", []),
        ("each(func(c os.File) { c.Close() })", []),
        ("{ var c os.File; c.Close() }", []),
        # the alias of a type switch has the case's type, and the operand's in a case of several types
        (
            "switch c := any.(type) { case *Order: c.Close()\n case *Cart: c.Close()\n case int, string: c.Close()\n default: c.Close() }",
            ["Order.Close", "Cart.Close"],
        ),
        ("switch c := c.(type) { case *Order, nil: c.Close() }", ["Cart.Close"]),
        # the right side is read before the name is declared
        ("{ c := c.Next(); c.Close() }", ["Cart.Next", "Order.Close"]),
        # := gives a name of the same block no new variable
        ("c, err := open(); _ = err\n c.Close()", ["Cart.Close"]),
        # each name of a var has its own value's type
        ("var o, k = &Order{}, c\n o.Close()\n k.Close()", ["Order.Close", "Cart.Close"]),
        ("var o, err = open()\n o.Close()\n err.Close()", ["Order.Close"]),
        # a range that assigns declares nothing
        ("var o *Order\n for _, o = range orders { o.Close() }\n o.Close()", ["Order.Close", "Order.Close"]),
        # a local hides a function, in its block only
        ("{ ship := func() {}; ship() }", []),
        ("{ ship := func() {}; _ = ship }\n ship()", ["ship"]),
        ("{ const ship = 1; _ = ship }\n ship()", ["ship"]),
    ],
)
def test_a_call_links_through_the_innermost_declaration(tmp_path: Path, body: str, expected: list[str]) -> None:
    assert _calls(tmp_path, body) == expected


SAME = """
    package app
    type cart struct{}
    func (cart) Close() {}
    type Order struct{ c cart }
    func (Order) Close() {}
"""


@pytest.mark.parametrize(
    "code, calls",
    [
        ("func use(cart *Order, b cart) { b.Close() }", ["cart.Close"]),
        ("func use(cart *Order, b cart) { cart.Close() }", ["Order.Close"]),
        ("func use(cart *Order) (b cart) { b.Close(); return }", ["cart.Close"]),
        ("func use() { f := func(cart *Order, b cart) { b.Close() }; f(nil, cart{}) }", ["cart.Close"]),
        ("func (cart cart) join(b cart) cart { b.Close(); return cart }", ["cart.Close"]),
        ("func (cart Order) join(b cart) cart { b.Close(); cart.Close(); return b }", ["Order.Close", "cart.Close"]),
    ],
)
def test_a_parameter_begins_with_the_body(tmp_path: Path, code: str, calls: list[str]) -> None:
    """Go spec, "Declarations and scope"."""
    graph = link_module(tmp_path, {"a.go": f"{textwrap.dedent(SAME)}{code}\n"})
    found = [e for e in graph.added if e.type == EdgeType.CALLS]
    assert sorted({e.target_id.split(":")[1] for e in found}) == calls
    if "join" in code:
        user = next(n.id for n in graph.iter_nodes() if n.name == "join")
        used = [e.metadata["source_line"] for e in graph.added if e.type == EdgeType.USES_TYPE and e.source_id == user]
        assert used


def test_two_functions_with_a_type_of_one_name(tmp_path: Path) -> None:
    code = """
        package app
        func a(t any) { type has interface{ Elem() int }; t.(has).Elem() }
        func b(t any) { type has interface{ Elem() int }; t.(has).Elem() }
        func c(t any) { type has struct{ hidden }; var x has; x.Save() }
        type hidden struct{}
        func (hidden) Save() {}
    """
    graph = link_module(tmp_path, {"a.go": code})
    first, second = graph.calls("a.go:a"), graph.calls("a.go:b")
    lines = [n.start_line for n in graph.iter_nodes() if n.name == "Elem"]
    assert len(first) == len(second) == 1 and first != second and len(set(lines)) == 2
    assert graph.calls("a.go:c") == ["a.go:hidden.Save"]


@pytest.mark.parametrize("package_type_in", ["a.go", "b.go", "c.go"])
def test_a_function_s_type_and_the_package_s_of_the_same_name(tmp_path: Path, package_type_in: str) -> None:
    own = "func f{0}(t any) {{ type has interface{{ Elem() }}; t.(has).Elem() }}\n"
    files = {f"{f}.go": f"package app\n{own.format(f)}" for f in "ab"}  # on one line of two files
    files["c.go"] = "package app\nfunc use(h has) { h.Save() }\n"
    files[package_type_in] += "type has struct{}\nfunc (has) Save() {}\n"
    graph = link_module(tmp_path, files)
    assert graph.calls("a.go:fa") == ["a.go:has.Elem"]
    assert graph.calls("b.go:fb") == ["b.go:has.Elem"]
    assert graph.calls("c.go:use") == [f"{package_type_in}:has.Save"]


def test_a_function_s_type_that_names_itself(tmp_path: Path) -> None:
    code = """
        package app
        type cart struct{}
        func (cart) Close() {}
        func a() { type node struct{ next *node; c cart }; var n node; n.next.next.c.Close() }
        func b(t any) { type node interface{ Next() node; Cart() cart }; t.(node).Next().Cart().Close() }
        func c(t any) { type item struct{ cart }; type node interface{ Item() item }; t.(node).Item().Close() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:a") == ["a.go:cart.Close"]
    assert sorted(graph.calls("a.go:b")) == ["a.go:cart.Close", "a.go:node.Cart", "a.go:node.Next"]
    assert sorted(graph.calls("a.go:c")) == ["a.go:cart.Close", "a.go:node.Item"]


@pytest.mark.parametrize("package_has_one_too", [False, True])
def test_a_function_s_type_embeds_another_of_its_types(tmp_path: Path, package_has_one_too: bool) -> None:
    """What it can do through it is known to IMPLEMENTS too."""
    code = """
        package app
        type State interface { String() string; Tally() }
        type tally struct{}
        func (tally) String() string { return "" }
        func (tally) Tally() {}
        func write() {
            type accuracy struct { tally }
            type summary struct { accuracy; all map[string]accuracy }
            var s summary
            s.Tally(); s.all["x"].Tally()
        }
    """
    other = "package app\ntype accuracy struct{}\n" if package_has_one_too else "package app\n"
    graph = link_module(tmp_path, {"a.go": code, "b.go": other})
    assert sorted(e.source_id.split(":")[1] for e in graph.added if e.type == EdgeType.IMPLEMENTS and ":Interface" in e.target_id) == [
        "accuracy",
        "summary",
        "tally",
    ]
    assert graph.calls("a.go:write") == ["a.go:tally.Tally", "a.go:tally.Tally"]


@pytest.mark.parametrize(
    "body, calls",
    [
        ("cart.Close(c)", ["cart.Close"]),
        ("(*cart).Next(&c).Close()", ["cart.Close", "cart.Next"]),
        ("closer.Close(c)", ["closer.Close"]),
        ("lib.Box.Open(b)", ["Box.Open"]),
        ("(*lib.Box).Open(&b)", ["Box.Open"]),
        ("type own = cart; own.Close(c)", ["cart.Close"]),
        ("cart := b; cart.Open()", ["Box.Open"]),
    ],
)
def test_a_method_called_through_its_type(tmp_path: Path, body: str, calls: list[str]) -> None:
    """Go spec, "Method expressions"."""
    lib = "package lib\ntype Box struct{}\nfunc (Box) Open() {}\n"
    code = f"""
        package app
        import "shop/lib"
        type closer interface {{ Close() }}
        type cart struct{{}}
        func (cart) Close() {{}}
        func (*cart) Next() cart {{ return cart{{}} }}
        func use(c cart, b lib.Box) {{ {body} }}
    """
    graph = link_module(tmp_path, {"lib/lib.go": lib, "a.go": code})
    assert sorted(t.split(":")[1] for t in graph.calls("a.go:use")) == calls


def test_two_functions_with_an_interface_of_one_name_that_types_satisfy(tmp_path: Path) -> None:
    code = """
        package app
        type Disk struct{}
        func (Disk) Get() {}
        func has(x any) { type Elem interface{ Get() }; x.(Elem).Get() }
        func other(x any) { type Elem interface{ Get() }; x.(Elem).Get() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert [len(graph.calls(f"a.go:{f}")) for f in ("has", "other")] == [1, 1]
    assert graph.calls("a.go:has") != graph.calls("a.go:other")
    assert graph.calls("a.go:has", certain=False) == graph.calls("a.go:other", certain=False) == ["a.go:Disk.Get"]


@pytest.mark.parametrize(
    "types, use",
    [
        ("type a struct{ Tin }; type b struct{ a }", "var x b; x.a.Save()"),
        ("type a struct{ Tin }; type b struct{ *a }", "var x b; x.a.Save()"),
        ("type a struct{ Tin }", "var x struct{ a }; x.a.Save()"),
        ("type a interface{ Saver }; type b struct{ a }", "var x b; x.a.Save()"),
        ("type a = Tin; type b struct{ a }", "var x b; x.a.Save()"),
        ("type a[T any] struct{ Tin }; type b struct{ a[int] }", "var x b; x.a.Save()"),
    ],
)
def test_a_functions_type_embedded_in_another_is_a_field_of_its_name(tmp_path: Path, types: str, use: str) -> None:
    code = "package app\ntype Tin struct{}\nfunc (Tin) Save() {}\ntype Saver interface{ Save() }\n"
    graph = link_module(tmp_path, {"a.go": f"{code}func f() {{ {types}; {use} }}\n"})
    assert graph.calls("a.go:f") == ["a.go:Saver.Save" if "interface" in types else "a.go:Tin.Save"]


@pytest.mark.parametrize(
    "use",
    [
        "c := a + b; c.Get()",
        "(a + b).Get()",
        "c := new(a + b); c.Get()",
        "c := a << 2; c.Get()",
        "c := 2 * b; c.Get()",
        "c := -(a | b); c.Get()",
    ],
)
def test_an_operation_has_the_type_of_its_operands(tmp_path: Path, use: str) -> None:
    code = f"package app\ntype Kind int\nfunc (Kind) Get() {{}}\nfunc f(a, b Kind) {{ {use} }}\n"
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:f") == ["a.go:Kind.Get"]


def test_a_comparison_has_not(tmp_path: Path) -> None:
    code = "package app\ntype Kind int\nfunc (Kind) Get() {}\nfunc f(a, b Kind) { c := a == b; c.Get(); d := a < b && a != b; d.Get() }\n"
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:f") == []
