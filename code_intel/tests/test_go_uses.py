"""Whether a use of a Go definition that is gone from its place still means something: asked of the package, as the file of the use sees it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping

import pytest

from code_intel.review import go_uses
from code_intel.review.engine import review
from code_intel.review.model import Finding

ORDER = """package shop

type Order struct{ Items []string }

func (o Order) Total() int { return len(o.Items) }

func Price(o Order) int { return o.Total() }
"""
USER = "package shop\n\nfunc bill(o Order) int { return Price(o) + o.Total() }\n"
PRICE = "func Price(o Order) int { return o.Total() }\n"
TOTAL = "func (o Order) Total() int { return len(o.Items) }\n\n"
RENAMED = ORDER.replace("Order", "Purchase")
ALIAS = "\n// Deprecated: Order is called Purchase.\ntype Order = Purchase\n"
TEST = 'package shop\n\nimport "testing"\n\nfunc TestPrice(t *testing.T) {\n\tif Price(Order{}) != 0 {\n\t\tt.Fatal()\n\t}\n}\n'
MAIN = "\nfunc main() { println(bill(Order{})) }\n"


def _program(text: str) -> str:
    return text.replace("package shop", "package main")


def _told(git_repo, after: Mapping[str, str | None], before: dict[str, str] | None = None) -> list[str]:
    return [f.title for f in _findings(git_repo, after, before)]


def _findings(git_repo, after: Mapping[str, str | None], before: dict[str, str] | None = None) -> list[Finding]:
    repo = git_repo("shop")
    for path, text in ({"go.mod": "module example.com/shop\n\ngo 1.24\n"} | (before or {"order.go": ORDER, "bill.go": USER})).items():
        repo.write(path, text)
    repo.commit("before")
    for path, text in after.items():
        if text is None:
            (repo.path / path).unlink()
        else:
            repo.write(path, text)
    repo.commit("after")
    return [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "removed-still-referenced"]


WORKS = {
    "a type with an alias": {"order.go": RENAMED + ALIAS},
    "the alias in another file": {"order.go": RENAMED, "old.go": f"package shop\n{ALIAS}"},
    "a function as a variable": {"order.go": ORDER.replace("Price", "Cost") + "\nvar Price = Cost\n"},
    "a variable with a function of another package": {
        "order.go": 'package shop\n\nimport "example.com/shop/model"\n\ntype Order = model.Order\n\nvar Price = model.Price\n',
        "model/order.go": ORDER.replace("package shop", "package model"),
    },
    "a function in another file": {"order.go": ORDER.replace(PRICE, ""), "price.go": f"package shop\n\n{PRICE}"},
    "with other names for what it takes": {
        "order.go": ORDER.replace(PRICE, ""),
        "price.go": "package shop\n\nfunc Price(one Order) (sum int) { return 1 }\n",
    },
    "with a type that stands for the same through many": {
        "order.go": ORDER.replace(PRICE, ""),
        "price.go": "package shop\n\nfunc Price(o Order) T0 { return 1 }\n\n"
        + "".join(f"type T{i} = T{i + 1}\n" for i in range(8))
        + "type T8 = int\n",
    },
    "a method that the language's own error brings": {
        "order.go": ORDER.replace(TOTAL, "").replace("{ Items []string }", "{ error; Totals }") + "\ntype Totals interface{ Total() int }\n"
    },
    "one more that a call may leave out": {
        "order.go": ORDER.replace(PRICE, ""),
        "price.go": "package shop\n\nfunc Price(o Order, more ...int) int { return 1 }\n",
    },
    "a method of an embedded type": {
        "order.go": ORDER.replace("(o Order) Total", "(b base) Total")
        .replace("len(o.Items)", "b.n")
        .replace("{ Items []string }", "{ base }")
        + "\ntype base struct{ n int }\n"
    },
    "one for each system": {
        "order.go": ORDER.replace(PRICE, ""),
        "price_windows.go": f"package shop\n\n{PRICE}",
        "price_other.go": f"//go:build !windows\n\npackage shop\n\n{PRICE}",
    },
    "another signature, and each use with it": {
        "order.go": ORDER.replace(PRICE, ""),
        "price.go": "package shop\n\nfunc Price(o Order, tax int) int { return tax }\n",
        "bill.go": USER.replace("Price(o)", "Price(o, 2)"),
    },
}


@pytest.mark.parametrize("case", WORKS)
def test_a_use_that_still_works_is_not_told(git_repo, case: str) -> None:
    assert _told(git_repo, WORKS[case]) == []


@pytest.mark.parametrize("case", ["a type with an alias", "a function as a variable", "a function in another file"])
def test_nor_in_a_program(git_repo, case: str) -> None:
    before = {"order.go": _program(ORDER), "bill.go": _program(USER) + MAIN}
    assert _told(git_repo, {path: _program(text) for path, text in WORKS[case].items() if text is not None}, before) == []


@pytest.mark.parametrize(
    "after",
    [
        {"order.go": ORDER.replace(PRICE, ""), "help_test.go": f"package shop\n\n{PRICE}"},
        {"order.go": ORDER.replace("Price", "cost"), "export_test.go": "package shop\n\nvar Price = cost\n"},
    ],
    ids=["moved there", "a variable there"],
)
@pytest.mark.parametrize("beside", [False, True], ids=["in the package", "beside it"])
def test_a_test_sees_what_other_tests_of_the_package_declare(git_repo, after: dict[str, str], beside: bool) -> None:
    outside = TEST.replace("package shop\n\nimport", 'package shop_test\n\nimport "example.com/shop"\nimport').replace(
        "Price(Order{})", "shop.Price(shop.Order{})"
    )
    assert _told(git_repo, after, {"order.go": ORDER, "price_test.go": outside if beside else TEST}) == []


@pytest.mark.parametrize(
    "now",
    ["type A = B\n\ntype B = A\n\nfunc Price(o Order) A { return 1 }\n", "var Price = Other\n\nvar Other = Price\n"],
    ids=["types", "variables"],
)
def test_names_that_stand_for_each_other_in_a_circle(git_repo, now: str) -> None:
    """Go refuses them. The question ends, and says nothing of what it cannot know."""
    assert _told(git_repo, {"order.go": ORDER.replace(PRICE, ""), "price.go": f"package shop\n\n{now}"}) == []


TEMPLATE = 'package till\n\nimport _ "example.com/shop"\n\nvar page = `Use {{.price}} and price()`\n\ntype row struct{ price int }\n\nfunc one(price func() int) row { return row{price: price()} }\n'


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            {
                "price.go": "package shop\n\ntype Shop struct{}\n\nfunc price(n int) int { return n }\n",
                "bill.go": "package shop\n\nfunc (s *Shop) bill() int { return price(1) }\n",
            },
            {
                "price.go": "package shop\n\ntype Shop struct{}\n\nfunc (s *Shop) price(n int) int { return n }\n",
                "bill.go": "package shop\n\nfunc (s *Shop) bill() int { return s.price(1) }\n",
            },
        ),
        (
            {"price.go": "package shop\n\nfunc price() int { return 1 }\n\nvar _ = price\n", "till/page.go": TEMPLATE},
            {"price.go": "package shop\n"},
        ),
        (
            {
                "price.go": "package shop\n\nfunc Price() int { return 1 }\n",
                "till/page.go": 'package till\n\nimport "example.com/shop"\n\nfunc page() int { return shop.Price() }\n',
            },
            {
                "price.go": "package shop\n\nfunc Cost() int { return 1 }\n",
                "till/page.go": 'package till\n\nimport "example.com/shop"\n\nfunc page() int { Price := shop.Cost(); return Price }\n',
            },
        ),
        (
            {
                "price.go": "package shop\n\nfunc price() int { return 1 }\n",
                "bill.go": "package shop\n\ntype row struct{ price int }\n\nfunc bill() row { return row{price: price()} }\n",
            },
            {
                "price.go": "package shop\n",
                "bill.go": "package shop\n\ntype row struct{ price int }\n\nfunc bill() row { return row{price: 1} }\n",
            },
        ),
    ],
    ids=[
        "a method has the name now",
        "a word in a text, a field and a parameter of another package",
        "a variable has the name now",
        "a field of a literal",
    ],
)
def test_a_word_that_means_something_else_is_no_use(git_repo, before: dict[str, str], after: dict[str, str]) -> None:
    assert _told(git_repo, after, before) == []


def _doubled(sign: str, levels: int) -> str:
    """`c1 = c0 + c0`, `c2 = c1 + c1`: each name has two ways to every one before it."""
    return "".join(f"\tc{i} = c{i - 1} {sign} c{i - 1}\n" for i in range(1, levels + 1))


# (the new parameter, the code with the call, whether Go refuses it); `price(1)` was right with an int before
VALUES = {
    "a constant by its name": ("x uint8", "const n = 8\n\nfunc bill() { price(1 << n) }", True),
    "one less": ("x uint8", "const n = 7\n\nfunc bill() { price(1 << n) }", False),
    "a constant in the function": ("x uint8", "func bill() {\n\tconst n = 8\n\tprice(1 << n)\n}", True),
    "one with a type counts the shifts": ("x uint8", "const n uint = 7\n\nfunc bill() { price(1 << n) }", False),
    "the third line of a group": ("x uint8", "const (\n\t_ = 1 << (4 * iota)\n\tfour\n\teight\n)\n\nfunc bill() { price(eight) }", True),
    "the second line of a group": ("x uint8", "const (\n\t_ = 1 << (4 * iota)\n\tfour\n\teight\n)\n\nfunc bill() { price(four) }", False),
    "a constant of Go's library, whose source is not read": ("x uint8", 'import "math"\n\nfunc bill() { price(math.MaxInt16) }', False),
    "a whole quotient": ("x int8", "func bill() { price(255 / 2) }", False),
    "a fraction as quotient": ("x int8", "func bill() { price(255 / 2.0) }", True),
    "a variable set from a constant": ("x int64", "const n = 1\n\nfunc bill() {\n\tm := n\n\tprice(m)\n}", True),
    "shifted by a constant, for a fraction": ("x float64", "func bill() { price(1 << 3) }", False),
    "shifted by a constant with a name, for a fraction": ("x float64", "const n = 3\n\nfunc bill() { price(1 << n) }", False),
    "shifted by a variable, for a fraction": ("x float64", "func bill(n uint) { price(1 << n) }", True),
    "a constant of one block, not of another": (
        "x int8",
        "func here() {\n\tconst x = 256\n\tprice(x)\n}\n\nfunc there() {\n\tconst x = 1\n\tprice(x)\n}",
        True,
    ),
    "a type of its own": ("x cents", "type cents int\n\nfunc bill(n int) { price(n) }", True),
    "a value of it": ("x cents", "type cents int\n\nfunc bill(n cents) { price(n) }", False),
    "a list for a type made of one": ("x list", "type list []int\n\nfunc bill(n []int) { price(n) }", False),
    "another list": ("x list", "type list []int\n\nfunc bill(n []int8) { price(n) }", True),
    "a file for a reader": ("x io.Reader", 'import (\n\t"io"\n\t"os"\n)\n\nvar _ io.Reader\n\nfunc bill(f *os.File) { price(f) }', False),
    "a number for an interface with methods": ("x error", "func bill() { price(1) }", True),
    "a text for a type made of texts": ("x name", 'type name string\n\nfunc bill() { price("a") }', False),
    "too long a text of a shift": ("x string", "func bill() { price(1 << 3) }", True),
    "made a type of another package": ("x time.Duration", 'import "time"\n\nfunc bill() { price(time.Duration(1)) }', False),
    "made another type of that package": ("x time.Duration", 'import "time"\n\nfunc bill() { price(time.Month(1)) }', True),
    "made one of it under another name": ("x time.Duration", 'import clock "time"\n\nfunc bill(n int) { price(clock.Duration(n)) }', False),
    "a new one of it": ("x *time.Time", 'import "time"\n\nfunc bill() { price(new(time.Time)) }', False),
    "a list of its types": ("x []time.Month", 'import "time"\n\nfunc bill() { price(make([]time.Month, 1)) }', False),
    "a literal of it": ("x time.Time", 'import "time"\n\nfunc bill() { price(time.Time{}) }', False),
    "a long sum": ("x int16", f"func bill() {{ price({' + '.join(['1'] * 300)}) }}", False),
    "a long sum that is too much": ("x uint8", f"func bill() {{ price({' + '.join(['1'] * 300)}) }}", True),
    "a long sum of a variable": ("x int64", f"func bill(n int) {{ price({' + '.join(['n'] * 300)}) }}", True),
    "a number that grows without an end": ("x int64", f"const (\n\tc0 = 3\n{_doubled('*', 40)})\n\nfunc bill() {{ price(c40) }}", False),
}


@pytest.mark.parametrize("case", VALUES)
def test_a_value_is_worked_out_where_it_is_declared(git_repo, case: str) -> None:
    now, use, breaks = VALUES[case]
    imports = "".join(f'import "{package}"\n\n' for package in ("io", "time") if f"{package}." in now)
    before = {"price.go": "package shop\n\nfunc price(x int) {}\n", "bill.go": f"package shop\n\n{use}\n"}
    told = _told(git_repo, {"price.go": "package shop\n", "moved.go": f"package shop\n\n{imports}func price({now}) {{}}\n"}, before)
    assert bool(told) == breaks


@pytest.mark.parametrize("own_first", [True, False])
@pytest.mark.parametrize(("its", "own"), [(300, 8), (8, 300)])
def test_a_package_and_its_test_package_stand_in_one_folder(git_repo, its: int, own: int, own_first: bool) -> None:
    calls = {"Max": "func a() { shop.Price(Max) }\n", "shop.Max": "func b() { shop.Price(shop.Max) }\n"}
    lines = list(calls.values()) if own_first else list(calls.values())[::-1]
    price = f"package shop\n\nconst Max = {its}\n"
    test = f'package shop_test\n\nimport "example.com/shop"\n\nconst Max = {own}\n\n{"".join(lines)}'
    before = {"price.go": f"{price}\nfunc Price(x int) {{}}\n", "bill_test.go": test}
    found = _findings(git_repo, {"price.go": price, "rate.go": "package shop\n\nfunc Price(x uint8) {}\n"}, before)
    too_large = calls["shop.Max" if its == 300 else "Max"]
    assert [e.line for f in found for e in f.evidence if e.path == "bill_test.go"] == [7 + lines.index(too_large)]


def test_a_name_on_every_line_and_a_value_with_many_ways_are_worked_out_once(git_repo, monkeypatch) -> None:
    asked: Counter[tuple[str, object]] = Counter()

    def counted(of, method: str, key) -> None:
        plain = getattr(of, method)
        monkeypatch.setattr(of, method, lambda *given: (asked.update([(method, key(*given))]), plain(*given))[1])

    counted(go_uses, "_names", lambda _ctx, gone, path: (gone.id, path))
    counted(go_uses._Calls, "_declares", lambda _calls, name: name.start_byte)
    counted(go_uses._Calls, "_of_declaration", lambda _calls, name: name.start_byte)
    lines = "".join(f"\tprice({i})\n" for i in range(50))
    use = (
        f"package shop\n\nconst (\n\tc0 = 1\n{_doubled('+', 15)})\n\nfunc bill(n any) {{\n{lines}\tprice(c15)\n}}\n\n"
        f"func all() {{\n\tc0 := other()\n{_doubled('+', 15).replace(' = ', ' := ')}\tprice(c15)\n}}\n"
    )
    before = {"price.go": "package shop\n\nfunc price(x int) {}\n", "bill.go": use}
    told = _told(git_repo, {"price.go": "package shop\n", "moved.go": "package shop\n\nfunc price(x int16) {}\n"}, before)
    assert told and {how for how, _at in asked} == {"_names", "_declares", "_of_declaration"} and set(asked.values()) == {1}


@pytest.mark.parametrize(
    ("call", "told"),
    [
        ("min(1, 2)", False),
        ("min()", True),
        ("min(true, false)", True),
        ('min("a", "b")', False),
        ("min(a, b)", False),
        ("min(c, c)", True),
    ],
)
def test_the_languages_own_function_has_to_take_the_call(git_repo, call: str, told: bool) -> None:
    use = f"package shop\n\nfunc bill(a, b int, c []int) {{ _ = {call} }}\n"
    before = {"own.go": "package shop\n\nfunc min(all ...any) int { return 1 }\n", "bill.go": use}
    assert bool(_told(git_repo, {"own.go": "package shop\n"}, before)) == told


@pytest.mark.parametrize(
    ("made", "use", "breaks"),
    [
        ("int64", "func bill() int { return int(Price(1)) }", False),
        ("struct{ N int }", "func bill() { _ = Price(1) }", True),
        ("struct{ N int }", "type row struct{ N int }\n\nfunc bill(r row) { _ = Price(r) }", False),
        ("struct{ N int }", "type row struct{ M int }\n\nfunc bill(r row) { _ = Price(r) }", True),
        ('struct {\n\tN int `json:"n"`\n}', "type row struct{ N int }\n\nfunc bill(r row) { _ = Price(r) }", False),
        ("interface{ Sum() int }", "type row struct{}\n\nfunc (row) Sum() int { return 1 }\n\nfunc bill(r row) { _ = Price(r) }", False),
        ("map[string]int", "func bill(n int) { _ = Price(n) }", True),
        ("*int", "func bill() { _ = Price(nil) }", False),
        ("[]byte", 'func bill() { _ = Price("a") }', False),
    ],
    ids=[
        "a number",
        "a struct",
        "the same fields",
        "other fields",
        "a tag",
        "an interface",
        "a map",
        "nothing for a pointer",
        "a text for bytes",
    ],
)
def test_a_function_that_is_a_type_now_is_a_conversion(git_repo, made: str, use: str, breaks: bool) -> None:
    before = {"price.go": "package shop\n\nfunc Price(x any) int { return 1 }\n", "bill.go": f"package shop\n\n{use}\n"}
    now = {"price.go": "package shop\n", "moved.go": f"package shop\n\ntype Price {made}\n"}
    assert bool(_told(git_repo, now, before)) == breaks


@pytest.mark.parametrize("stays", [False, True], ids=["the value has the new type", "the value has the old type"])
def test_a_method_may_move_to_the_type_that_the_value_has_now(git_repo, stays: bool) -> None:
    before = "package shop\n\ntype row struct{}\n\nfunc (row) sum() int { return 1 }\n\ntype till struct{}\n"
    after = before.replace("func (row) sum", "func (till) sum")
    use = "package shop\n\nfunc bill() int {\n\tr := row{}\n\treturn r.sum()\n}\n"
    told = _told(
        git_repo,
        {"price.go": after, "bill.go": use.replace("\tr :=", "\t// a word\n\tr :=") if stays else use.replace("row{}", "till{}")},
        {"price.go": before, "bill.go": use},
    )
    assert bool(told) == stays


# what a real change did beside the new signature: (the code around the call before, and after it), and whether the call breaks
TOGETHER = {
    "the variable gets the type too": (
        "func bill() int {\n\tx := 1\n\treturn Price(x)\n}",
        "func bill() int {\n\tx := int64(1)\n\treturn Price(x)\n}",
        False,
    ),
    "the variable gets another one": (
        "func bill() int {\n\tx := 1\n\treturn Price(x)\n}",
        "func bill() int {\n\tx := int8(1)\n\treturn Price(x)\n}",
        True,
    ),
    "the parameter gets the type too": (
        "func bill(\n\tx int,\n) int {\n\treturn Price(x)\n}",
        "func bill(\n\tx int64,\n) int {\n\treturn Price(x)\n}",
        False,
    ),
    "the field gets the type too": (
        "type row struct {\n\tsum int\n}\n\nfunc bill(r *row) int {\n\treturn Price(r.sum)\n}",
        "type row struct {\n\tsum int64\n}\n\nfunc bill(r *row) int {\n\treturn Price(r.sum)\n}",
        False,
    ),
    "the field stays": (
        "type row struct {\n\tsum int\n}\n\nfunc bill(r *row) int {\n\treturn Price(r.sum)\n}",
        "type row struct {\n\tsum int\n}\n\n// a word\nfunc bill(r *row) int {\n\treturn Price(r.sum)\n}",
        True,
    ),
    "a map's value gets the type too": (
        'func bill(m map[string]int) int {\n\treturn Price(m["a"])\n}',
        'func bill(m map[string]int64) int {\n\treturn Price(m["a"])\n}',
        False,
    ),
    "a map's value gets another one": (
        'func bill(m map[string]int) int {\n\treturn Price(m["a"])\n}',
        'func bill(m map[string]int8) int {\n\treturn Price(m["a"])\n}',
        True,
    ),
    "a map's key in a loop gets the type too": (
        "func bill(m map[int][2]string) (n int) {\n\tfor k := range m {\n\t\tn += Price(k)\n\t}\n\treturn\n}",
        "func bill(m map[int64][2]string) (n int) {\n\tfor k := range m {\n\t\tn += Price(k)\n\t}\n\treturn\n}",
        False,
    ),
    "a map's key in a loop gets another one": (
        "func bill(m map[int][2]string) (n int) {\n\tfor k := range m {\n\t\tn += Price(k)\n\t}\n\treturn\n}",
        "func bill(m map[int8][2]string) (n int) {\n\tfor k := range m {\n\t\tn += Price(k)\n\t}\n\treturn\n}",
        True,
    ),
    "each of a list gets the type too": (
        "func bill(all []int) (n int) {\n\tfor _, x := range all {\n\t\tn += Price(x)\n\t}\n\treturn\n}",
        "func bill(all []int64) (n int) {\n\tfor _, x := range all {\n\t\tn += Price(x)\n\t}\n\treturn\n}",
        False,
    ),
    "each of a list gets another one": (
        "func bill(all []int) (n int) {\n\tfor _, x := range all {\n\t\tn += Price(x)\n\t}\n\treturn\n}",
        "func bill(all []int8) (n int) {\n\tfor _, x := range all {\n\t\tn += Price(x)\n\t}\n\treturn\n}",
        True,
    ),
    "one of an array behind a pointer gets the type too": (
        "type few [3]int\n\nfunc bill(all *few) int {\n\treturn Price(all[1])\n}",
        "type few [3]int64\n\nfunc bill(all *few) int {\n\treturn Price(all[1])\n}",
        False,
    ),
    "one of an array behind a pointer gets another one": (
        "type few [3]int\n\nfunc bill(all *few) int {\n\treturn Price(all[1])\n}",
        "type few [3]int8\n\nfunc bill(all *few) int {\n\treturn Price(all[1])\n}",
        True,
    ),
    "what a channel gives gets the type too": (
        "func bill(c <-chan int) int {\n\tx, ok := <-c\n\t_ = ok\n\treturn Price(x) + Price(<-c)\n}",
        "func bill(c <-chan int64) int {\n\tx, ok := <-c\n\t_ = ok\n\treturn Price(x) + Price(<-c)\n}",
        False,
    ),
    "what a channel gives gets another one": (
        "func bill(c <-chan int) int {\n\tx, ok := <-c\n\t_ = ok\n\treturn Price(x) + Price(<-c)\n}",
        "func bill(c <-chan int8) int {\n\tx, ok := <-c\n\t_ = ok\n\treturn Price(x) + Price(<-c)\n}",
        True,
    ),
    "what the text does not say": (
        "func bill(x any) int {\n\tswitch y := x.(type) {\n\tcase int:\n\t\treturn Price(y)\n\t}\n\treturn 0\n}",
        "func bill(x any) int {\n\tswitch y := x.(type) {\n\tcase int64:\n\t\treturn Price(y)\n\t}\n\treturn 0\n}",
        False,
    ),
    "the method that gives it gives the type too": (
        "type row struct{}\n\nfunc (row) sum() int { return 1 }\n\nfunc bill(r row) int {\n\treturn Price(r.sum())\n}",
        "type row struct{}\n\nfunc (row) sum() int64 { return 1 }\n\nfunc bill(r row) int {\n\treturn Price(r.sum())\n}",
        False,
    ),
}


@pytest.mark.parametrize("case", TOGETHER)
def test_a_call_is_judged_as_it_stands_after_the_change(git_repo, case: str) -> None:
    before, after, breaks = TOGETHER[case]
    now = {
        "price.go": "package shop\n",
        "moved.go": "package shop\n\nfunc Price(x int64) int { return 1 }\n",
        "bill.go": f"package shop\n\n{after}\n",
    }
    old = {"price.go": "package shop\n\nfunc Price(x int) int { return 1 }\n", "bill.go": f"package shop\n\n{before}\n"}
    assert bool(_told(git_repo, now, old)) == breaks


@pytest.mark.parametrize(
    ("before", "after", "use", "breaks"),
    [
        ("(x int) int", "(x int) (int, error)", "func bill() (\n\tint, error,\n) {\n\treturn Price(1)\n}", False),
        ("(x int) int", "(x int) (int, error)", "func bill() (\n\tn int,\n) {\n\tn = Price(1)\n\treturn\n}", True),
        (
            "(on func(int)) int",
            "(on func(int, error)) int",
            "func bill() int {\n\treturn Price(told)\n}\n\nfunc told(n int, err error) {}",
            False,
        ),
        ("(on func(int)) int", "(on func(int, error)) int", "func bill() int {\n\treturn Price(told)\n}\n\nfunc told(n int) {}", True),
        (
            "(a, b int) int",
            "(a, b, c int) int",
            "func bill() int {\n\treturn Price(all())\n}\n\nfunc all() (a, b, c int) { return 1, 2, 3 }",
            False,
        ),
        ("(all []interface{}) int", "(all []any) int", "func bill(all []any) int {\n\treturn Price(all)\n}", False),
    ],
    ids=[
        "it returns both results",
        "it takes one of them",
        "a function of the new kind",
        "a function of the old kind",
        "what gives them all",
        "another word for the type",
    ],
)
def test_what_the_place_takes_and_gives_is_what_it_is_now(git_repo, before: str, after: str, use: str, breaks: bool) -> None:
    old = {
        "price.go": f"package shop\n\nfunc Price{before} {{ panic(1) }}\n",
        "bill.go": "package shop\n\n"
        + use.replace("\tint, error,\n", "\tint,\n")
        .replace("(n int, err error)", "(n int)")
        .replace("(a, b, c int) { return 1, 2, 3 }", "(a, b int) { return 1, 2 }")
        + "\n",
        "any.go": "//go:build !go1.18\n\npackage shop\n\ntype any = interface{}\n",
    }
    now = {
        "price.go": "package shop\n",
        "moved.go": f"package shop\n\nfunc Price{after} {{ panic(1) }}\n",
        "bill.go": f"package shop\n\n{use}\n",
    }
    assert bool(_told(git_repo, now, old)) == breaks


@pytest.mark.parametrize(
    ("go", "name", "told"),
    [("1.24", "min", False), ("1.20", "min", True), ("1.18", "any", False), ("1.17", "any", True)],
    ids=["min, and Go has it", "min, and that Go has none", "any, and Go has it", "any, and that Go has none"],
)
def test_a_name_that_the_language_has_itself_takes_the_place_of_ones_own(git_repo, go: str, name: str, told: bool) -> None:
    """`min` is built in since Go 1.21 and `any` since 1.18, for the modules that ask for it."""
    own = {"min": "func min(a, b int) int { return a }", "any": "type any = interface{}"}[name]
    use = {"min": "func bill() int { return min(1, 2) }", "any": "func bill(x any) {}"}[name]
    before = {
        "go.mod": f"module example.com/shop\n\ngo {go}\n",
        "own.go": f"package shop\n\n{own}\n",
        "bill.go": f"package shop\n\n{use}\n",
    }
    assert bool(_told(git_repo, {"own.go": "package shop\n"}, before)) == told


def test_a_dot_import_brings_the_name_itself(git_repo) -> None:
    user = 'package till\n\nimport . "example.com/shop"\n\nfunc page() int { return Price() }\n'
    before = {"price.go": "package shop\n\nfunc Price() int { return 1 }\n", "till/a.go": user}
    assert _told(git_repo, {"price.go": "package shop\n"}, before) == ["`Price` was removed but 1 reference(s) still use `Price`"]


def test_a_use_from_another_package_is_one_of_its_name_there(git_repo) -> None:
    user = 'package till\n\nimport {} "example.com/shop"\n\nfunc page() int {{ return {}.Price() }}\n'
    before = {
        "price.go": "package shop\n\nfunc Price() int { return 1 }\n",
        "till/a.go": user.format("", "shop"),
        "drawer/b.go": user.format("old", "old").replace("till", "drawer"),
    }
    assert _told(git_repo, {"price.go": "package shop\n"}, before) == ["`Price` was removed but 2 reference(s) still use `Price`"]


WHOLE = "package shop\n\nfunc Price(x int) int { return x }\n\nfunc Keep() {}\n"


@pytest.mark.parametrize(
    ("now", "use", "breaks"),
    [
        ("func Price(x int64) int { return 1 }", "func bill() int { return Price(1) }", False),
        ("func Price(x int64) int { return 1 }", "func bill() int { return Price(-(2 + 'a')) }", False),
        ("func Price(x int64) int { return 1 }", "func bill(x int) int { return Price(x) }", True),
        ("func Price(x int64) int { return 1 }", "func bill(x int) int { return Price(x + 1) }", True),
        ("func Price(x string) int { return 1 }", "func bill() int { return Price(1) }", True),
        ("func Price(x float64) int { return 1 }", "func bill() int { return Price(1) }", False),
        ("func Price(x any) int { return 1 }", "func bill(x int) int { return Price(x) }", False),
        ("func Price(x cents) int { return 1 }\n\ntype cents int", "func bill() int { return Price(1) }", False),
        ("func Price(x, y int) int { return 1 }", "func bill(x int) int { return Price(x) }", True),
        ("func Price(x, y int) int { return 1 }", "func two() (int, int) { return 1, 2 }\n\nfunc bill() int { return Price(1) }", True),
        ("func Price(x int) (int, error) { return 1, nil }", "func bill(x int) int { return Price(x) }", True),
        ("func Price(x int) (int, error) { return 1, nil }", "func bill(x int) { Price(x) }", False),
        ("func Price(x int) int64 { return 1 }", "func bill(x int) { _ = Price(x) }", False),
        ("func Price[T any](x T) T { return x }", "func bill(x int) int { return Price(x) }", False),
        (
            "func Price(x int64) int { return 1 }",
            "func bill(x int) int { return Price(x) }\n\nfunc other() int { const x = 1; return x }",
            True,
        ),
        ("func Price(x int64) int { return 1 }", "func bill() int { const x = 1; return Price(x) }", False),
        ("func Price(x int64) int { return 1 }", "func bill() int { const x int = 1; return Price(x) }", True),
        ("func Price(x int64) int { return 1 }", "const limit = 1\n\nfunc bill() int { return Price(limit) }", False),
        ("func Price(x int64) int { return 1 }", "const limit = 1\n\nfunc bill(limit int) int { return Price(limit) }", True),
        ("func Price(x int64) int { return 1 }", "var limit = 1\n\nfunc bill() int { return Price(limit) }", True),
        ("func Price(x int64) int { return 1 }", "func bill() int { return Price(min(1, 2)) }", False),
        ("func Price(x int64) int { return 1 }", 'func bill() int { return Price(len("a")) }', True),
        (
            "func Price(x int64) int { return 1 }",
            "func bill() int { return Price(1) + goods{}.Price(1, 2) }\n\ntype goods struct{}\n\nfunc (goods) Price(a, b int) int { return a }",
            False,
        ),
        ("func Price(x int64) int { return 1 }", "func one() int { return 1 }\n\nfunc bill() int { return Price(one()) }", True),
        ("func Price(x any) int { return 1 }", "func one() int { return 1 }\n\nfunc bill() int { return Price(one()) }", False),
        ("func Price(x int64) int { return 1 }", "func bill(n uint) int { return Price(1 << n) }", False),
        ("func Price(x float64) int { return 1 }", "func bill(n uint) int { return Price(1 << n) }", True),
        ("func Price(x int64) int { return 1 }", "func bill(n int) int { return Price(n << 1) }", True),
        ("func Price(x int8) int { return 1 }", "func bill() int { return Price(256) }", True),
        ("func Price(x int8) int { return 1 }", "func bill() int { return Price(1<<4*(3+0x5) + 0b1) }", True),
        ("func Price(x int8) int { return 1 }", "func bill() int { return Price(1<<7 - 1) }", False),
        ("func Price(x uint) int { return 1 }", "func bill() int { return Price(-1) }", True),
        ("func Price(x int8) int { return 1 }", "func bill() int { return Price(2.0 * 100) }", True),
        ("func Price(x int8) int { return 1 }", "func bill() int { return Price(2.5 * 4) }", False),
        ("func Price(x any) int { return 1 }", "func bill(a int) int { return Price(a) }\n\nvar _ = 1 == 2", False),
        ("func Price(x int64) int { return 1 }", "func bill() int { return Price(+'a') }", False),
    ],
    ids=[
        "a number",
        "a reckoned number",
        "a variable",
        "a sum with a variable",
        "a number for a text",
        "a number for a fraction",
        "anything",
        "a number for a named type",
        "one more",
        "one more, a number",
        "one result more",
        "nobody takes the results",
        "another result",
        "any type",
        "a constant of another function",
        "a constant of its own",
        "a constant with a type",
        "a constant of the package",
        "a parameter named like it",
        "a variable of the package",
        "the least of two numbers",
        "a length",
        "another one of the name on the line",
        "what a call gives",
        "what a call gives, to anything",
        "one shifted by a variable",
        "one shifted by a variable, for a fraction",
        "a variable that is shifted",
        "a number too large",
        "a reckoned number too large",
        "the largest that fits",
        "less than nothing",
        "a fraction for a whole number",
        "a fraction that is whole",
        "beside a comparison",
        "a letter",
    ],
)
def test_another_signature_breaks_the_calls_that_do_not_fit_it(git_repo, now: str, use: str, breaks: bool) -> None:
    """Each as Go says: a constant takes the type that is asked for (Go spec, "Constants", "Assignability")."""
    after = {"price.go": WHOLE.replace("func Price(x int) int { return x }\n\n", ""), "moved.go": f"package shop\n\n{now}\n"}
    told = _told(git_repo, after, {"price.go": WHOLE, "bill.go": f"package shop\n\n{use}\n"})
    assert bool(told) == breaks


BROKEN = {
    "gone": ({"order.go": ORDER.replace("Price", "Cost")}, ["`Price` was renamed to `Cost` but 1 reference(s) still use `Price`"]),
    "its type stays by an alias": (
        {"order.go": RENAMED.replace("Total", "Sum") + ALIAS},
        ["`Order.Total` was removed but 1 reference(s) still use `Total`"],
    ),
    "only in a test": (
        {"order.go": ORDER.replace(PRICE, ""), "help_test.go": f"package shop\n\n{PRICE}"},
        ["`Price` was moved but 1 reference(s) still use `Price`"],
    ),
    "on one system only": (
        {"order.go": ORDER.replace(PRICE, ""), "price_windows.go": f"package shop\n\n{PRICE}"},
        ["`Price` was removed on every system but windows but 1 reference(s) still use `Price`"],
    ),
    "a constant now": (
        {"order.go": ORDER.replace(PRICE, "const Price = 3\n")},
        ["`Price` was removed but 1 reference(s) still use `Price`"],
    ),
    "a struct now": (
        {"order.go": ORDER.replace(PRICE, "type Price struct{ N int }\n")},
        ["`Price` was removed but 1 reference(s) still use `Price`"],
    ),
    "a field now": (
        {"order.go": ORDER.replace(TOTAL, "").replace("Items []string", "Items []string; Total int").replace("o.Total()", "o.Total")},
        ["`Order.Total` was removed but 1 reference(s) still use `Total`"],
    ),
    "one parameter more": (
        {"order.go": ORDER.replace(PRICE, ""), "price.go": "package shop\n\nfunc Price(o Order, tax int) int { return o.Total() + tax }\n"},
        ["`Price` was moved but 1 reference(s) still use `Price`"],
    ),
    "a variable of another signature": (
        {"order.go": ORDER.replace("func Price(o Order)", "func Cost(o Order, tax int)") + "\nvar Price = Cost\n"},
        ["`Price` was renamed to `Cost` but 1 reference(s) still use `Price`"],
    ),
}


@pytest.mark.parametrize("case", BROKEN)
def test_a_use_that_breaks_is_told(git_repo, case: str) -> None:
    after, titles = BROKEN[case]
    assert _told(git_repo, after) == titles
