"""Whether a use of a Go definition that is gone from its place still means something: asked of the package, as the file of the use sees it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from pathlib import Path

import pytest

from code_intel.review import go_uses
from code_intel.review.checks import check_call_bindings, check_go_calls, check_removed_references
from code_intel.review.engine import review, review_snapshots
from code_intel.review.linemap import diff_texts
from code_intel.review.model import Finding
from code_intel.review.snapshot import SnapshotBuilder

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


def _told(after: Mapping[str, str | None], before: dict[str, str] | None = None) -> list[str]:
    return [f.title for f in _findings(after, before)]


def _findings(after: Mapping[str, str | None], before: dict[str, str] | None = None) -> list[Finding]:
    found = _reviewed(before or {"order.go": ORDER, "bill.go": USER}, after)
    return [f for f in found if f.rule == "removed-still-referenced"]


def _reviewed(before: Mapping[str, str], after: Mapping[str, str | None]) -> list[Finding]:
    """What the review says of the change, by the checks that tell of a use that breaks. The two sides are folders, not commits: git would take
    more than half of the time."""
    before = {"go.mod": "module example.com/shop\n\ngo 1.24\n", **before}
    now = {path: text for path, text in {**before, **after}.items() if text is not None}
    with SnapshotBuilder(Path()) as builder:
        sides = []
        for name, files in (("before", before), ("after", now)):
            for path, text in files.items():
                (builder.scratch() / name / path).parent.mkdir(parents=True, exist_ok=True)
                (builder.scratch() / name / path).write_text(text)
            sides.append(builder.from_dir(builder.scratch() / name, sorted(files), label=name))
        changed = {path: (before.get(path), now.get(path)) for path in before.keys() | now.keys() if before.get(path) != now.get(path)}
        base, head = sides
        checks = (check_call_bindings, check_go_calls, check_removed_references)
        return review_snapshots(base, head, diff_texts(changed), checks=checks).findings


def test_a_review_of_two_commits_tells_both_kinds(git_repo) -> None:
    """As a user has it: with git, and with the checks that a review runs by itself. All other cases here take the short way."""
    repo = git_repo("shop")
    shop = "package shop\n\nfunc Cost(x int) int { return x }\n"
    repo.write("go.mod", "module example.com/shop\n\ngo 1.24\n")
    repo.write("price.go", f"{shop}\nfunc Price(x int) int {{ return x }}\n")
    repo.write("bill.go", "package shop\n\nfunc bill(x int) int { return Price(x) }\n\nfunc sum(x int) int { return Cost(x) }\n")
    repo.commit("before")
    repo.write("price.go", shop.replace("x int)", "x int64)"))
    repo.commit("after")
    found = [(f.rule, [(e.path, e.line) for e in f.evidence]) for f in review(repo.path, "HEAD~1..HEAD").findings]
    assert [at for rule, at in found if rule == "removed-still-referenced"] == [[("bill.go", 3)]]
    assert [at for rule, at in found if rule == "broken-call"] == [[("bill.go", 5)]]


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
def test_a_use_that_still_works_is_not_told(case: str) -> None:
    assert _told(WORKS[case]) == []


@pytest.mark.parametrize("case", ["a type with an alias", "a function as a variable", "a function in another file"])
def test_nor_in_a_program(case: str) -> None:
    before = {"order.go": _program(ORDER), "bill.go": _program(USER) + MAIN}
    assert _told({path: _program(text) for path, text in WORKS[case].items() if text is not None}, before) == []


@pytest.mark.parametrize(
    "after",
    [
        {"order.go": ORDER.replace(PRICE, ""), "help_test.go": f"package shop\n\n{PRICE}"},
        {"order.go": ORDER.replace("Price", "cost"), "export_test.go": "package shop\n\nvar Price = cost\n"},
    ],
    ids=["moved there", "a variable there"],
)
@pytest.mark.parametrize("beside", [False, True], ids=["in the package", "beside it"])
def test_a_test_sees_what_other_tests_of_the_package_declare(after: dict[str, str], beside: bool) -> None:
    outside = TEST.replace("package shop\n\nimport", 'package shop_test\n\nimport "example.com/shop"\nimport').replace(
        "Price(Order{})", "shop.Price(shop.Order{})"
    )
    assert _told(after, {"order.go": ORDER, "price_test.go": outside if beside else TEST}) == []


@pytest.mark.parametrize(
    "now",
    ["type A = B\n\ntype B = A\n\nfunc Price(o Order) A { return 1 }\n", "var Price = Other\n\nvar Other = Price\n"],
    ids=["types", "variables"],
)
def test_names_that_stand_for_each_other_in_a_circle(now: str) -> None:
    """Go refuses them. The question ends, and says nothing of what it cannot know."""
    assert _told({"order.go": ORDER.replace(PRICE, ""), "price.go": f"package shop\n\n{now}"}) == []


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
def test_a_word_that_means_something_else_is_no_use(before: dict[str, str], after: dict[str, str]) -> None:
    assert _told(after, before) == []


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
def test_a_value_is_worked_out_where_it_is_declared(case: str) -> None:
    now, use, breaks = VALUES[case]
    imports = "".join(f'import "{package}"\n\n' for package in ("io", "time") if f"{package}." in now)
    before = {"price.go": "package shop\n\nfunc price(x int) {}\n", "bill.go": f"package shop\n\n{use}\n"}
    told = _told({"price.go": "package shop\n", "moved.go": f"package shop\n\n{imports}func price({now}) {{}}\n"}, before)
    assert bool(told) == breaks


@pytest.mark.parametrize("own_first", [True, False])
@pytest.mark.parametrize(("its", "own"), [(300, 8), (8, 300)])
def test_a_package_and_its_test_package_stand_in_one_folder(its: int, own: int, own_first: bool) -> None:
    calls = {"Max": "func a() { shop.Price(Max) }\n", "shop.Max": "func b() { shop.Price(shop.Max) }\n"}
    lines = list(calls.values()) if own_first else list(calls.values())[::-1]
    price = f"package shop\n\nconst Max = {its}\n"
    test = f'package shop_test\n\nimport "example.com/shop"\n\nconst Max = {own}\n\n{"".join(lines)}'
    before = {"price.go": f"{price}\nfunc Price(x int) {{}}\n", "bill_test.go": test}
    found = _findings({"price.go": price, "rate.go": "package shop\n\nfunc Price(x uint8) {}\n"}, before)
    too_large = calls["shop.Max" if its == 300 else "Max"]
    assert [e.line for f in found for e in f.evidence if e.path == "bill_test.go"] == [7 + lines.index(too_large)]


def test_a_name_on_every_line_and_a_value_with_many_ways_are_worked_out_once(monkeypatch) -> None:
    asked: Counter[tuple[str, object]] = Counter()

    def counted(of, method: str, key) -> None:
        plain = getattr(of, method)
        monkeypatch.setattr(of, method, lambda *given: (asked.update([(method, key(*given))]), plain(*given))[1])

    counted(go_uses, "_names", lambda _ctx, gone, path, sure: (gone.id, path, sure))
    counted(go_uses._Calls, "_declares", lambda _calls, name: name.start_byte)
    counted(go_uses._Calls, "_of_declaration", lambda _calls, name: name.start_byte)
    lines = "".join(f"\tprice({i})\n" for i in range(50))
    use = (
        f"package shop\n\nconst (\n\tc0 = 1\n{_doubled('+', 15)})\n\nfunc bill(n any) {{\n{lines}\tprice(c15)\n}}\n\n"
        f"func all() {{\n\tc0 := other()\n{_doubled('+', 15).replace(' = ', ' := ')}\tprice(c15)\n}}\n"
    )
    before = {"price.go": "package shop\n\nfunc price(x int) {}\n", "bill.go": use}
    told = _told({"price.go": "package shop\n", "moved.go": "package shop\n\nfunc price(x int16) {}\n"}, before)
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
        ('min(1, "2")', True),
        ("min(1, 2.5, 'a')", False),
        ("min(a, 2)", False),
        ("min(a, 2.5)", True),
        ('min(a, "b")', True),
        ("min(a, d)", True),
        ("min(d, 1 << 3)", False),
        ("max(a, min(b, 2))", False),
    ],
)
def test_the_languages_own_function_has_to_take_the_call(call: str, told: bool) -> None:
    use = f"package shop\n\nfunc bill(a, b int, c []int, d int64) {{ _ = {call} }}\n"
    before = {"own.go": "package shop\n\nfunc min(all ...any) int { return 1 }\n", "bill.go": use}
    assert bool(_told({"own.go": "package shop\n"}, before)) == told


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
def test_a_function_that_is_a_type_now_is_a_conversion(made: str, use: str, breaks: bool) -> None:
    before = {"price.go": "package shop\n\nfunc Price(x any) int { return 1 }\n", "bill.go": f"package shop\n\n{use}\n"}
    now = {"price.go": "package shop\n", "moved.go": f"package shop\n\ntype Price {made}\n"}
    assert bool(_told(now, before)) == breaks


@pytest.mark.parametrize("stays", [False, True], ids=["the value has the new type", "the value has the old type"])
def test_a_method_may_move_to_the_type_that_the_value_has_now(stays: bool) -> None:
    before = "package shop\n\ntype row struct{}\n\nfunc (row) sum() int { return 1 }\n\ntype till struct{}\n"
    after = before.replace("func (row) sum", "func (till) sum")
    use = "package shop\n\nfunc bill() int {\n\tr := row{}\n\treturn r.sum()\n}\n"
    told = _told(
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
def test_a_call_is_judged_as_it_stands_after_the_change(case: str) -> None:
    before, after, breaks = TOGETHER[case]
    now = {
        "price.go": "package shop\n",
        "moved.go": "package shop\n\nfunc Price(x int64) int { return 1 }\n",
        "bill.go": f"package shop\n\n{after}\n",
    }
    old = {"price.go": "package shop\n\nfunc Price(x int) int { return 1 }\n", "bill.go": f"package shop\n\n{before}\n"}
    assert bool(_told(now, old)) == breaks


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
def test_what_the_place_takes_and_gives_is_what_it_is_now(before: str, after: str, use: str, breaks: bool) -> None:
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
    assert bool(_told(now, old)) == breaks


@pytest.mark.parametrize(
    ("go", "name", "told"),
    [("1.24", "min", False), ("1.20", "min", True), ("1.18", "any", False), ("1.17", "any", True)],
    ids=["min, and Go has it", "min, and that Go has none", "any, and Go has it", "any, and that Go has none"],
)
def test_a_name_that_the_language_has_itself_takes_the_place_of_ones_own(go: str, name: str, told: bool) -> None:
    """`min` is built in since Go 1.21 and `any` since 1.18, for the modules that ask for it."""
    own = {"min": "func min(a, b int) int { return a }", "any": "type any = interface{}"}[name]
    use = {"min": "func bill() int { return min(1, 2) }", "any": "func bill(x any) {}"}[name]
    before = {
        "go.mod": f"module example.com/shop\n\ngo {go}\n",
        "own.go": f"package shop\n\n{own}\n",
        "bill.go": f"package shop\n\n{use}\n",
    }
    assert bool(_told({"own.go": "package shop\n"}, before)) == told


def test_a_dot_import_brings_the_name_itself() -> None:
    user = 'package till\n\nimport . "example.com/shop"\n\nfunc page() int { return Price() }\n'
    before = {"price.go": "package shop\n\nfunc Price() int { return 1 }\n", "till/a.go": user}
    assert _told({"price.go": "package shop\n"}, before) == ["`Price` was removed but 1 reference(s) still use `Price`"]


def test_a_use_from_another_package_is_one_of_its_name_there() -> None:
    user = 'package till\n\nimport {} "example.com/shop"\n\nfunc page() int {{ return {}.Price() }}\n'
    before = {
        "price.go": "package shop\n\nfunc Price() int { return 1 }\n",
        "till/a.go": user.format("", "shop"),
        "drawer/b.go": user.format("old", "old").replace("till", "drawer"),
    }
    assert _told({"price.go": "package shop\n"}, before) == ["`Price` was removed but 2 reference(s) still use `Price`"]


def test_a_package_uses_another_one_of_the_same_name() -> None:
    user = 'package shop\n\nimport core "example.com/shop"\n\nfunc page() int { return core.Price() }\n'
    before = {"price.go": "package shop\n\nfunc Price() int { return 1 }\n", "web/shop/page.go": user}
    assert _told({"price.go": "package shop\n"}, before) == ["`Price` was removed but 1 reference(s) still use `Price`"]


def test_the_import_leads_to_another_package_now_and_the_call_stays() -> None:
    price = "package shop\n\nfunc Price() int { return 1 }\n"
    user = 'package till\n\nimport "example.com/shop"\n\nfunc page() int { return shop.Price() }\n'
    before = {"price.go": price, "next/shop/price.go": price, "till/a.go": user}
    after = {"price.go": "package shop\n", "till/a.go": user.replace('.com/shop"', '.com/shop/next/shop"')}
    assert _told(after, before) == []


def test_two_packages_lose_a_function_of_the_same_name() -> None:
    imports = 'import (\n\t"example.com/shop/a"\n\t"example.com/shop/b"\n)\n'
    user = f"package till\n\n{imports}\nfunc one() int {{ return a.Price() }}\n\nfunc two() int {{ return b.Price() }}\n"
    before = {f"{p}/price.go": f"package {p}\n\nfunc Price() int {{ return 1 }}\n" for p in "ab"} | {"till/a.go": user}
    found = _findings({f"{p}/price.go": f"package {p}\n" for p in "ab"}, before)
    assert {f.path: [e.line for e in f.evidence] for f in found} == {"a/price.go": [8], "b/price.go": [10]}


@pytest.mark.parametrize("before_too", [True, False])
def test_what_has_no_one_place_that_it_went_to_did_not_move(before_too: bool) -> None:
    price = "func Price(x int) int { return x }\n"
    others = {f"{p}/price.go": f"package {p}\n\n{price}" for p in ("a" if before_too else "ab")}
    before = {"price.go": f"package shop\n\n{price}", "bill.go": "package shop\n\nfunc bill() int { return Price(1) }\n"}
    told = _told({"price.go": "package shop\n", **others}, before | (others if before_too else {}))
    assert told == ["`Price` was removed but 1 reference(s) still use `Price`"]


def test_what_a_function_declares_inside_does_not_hide_what_it_takes() -> None:
    price = "package shop\n\nfunc Price(f func({}) int) int {{ return 1 }}\n"
    bill = "package shop\n\nfunc bill() int { return Price(func(x int) int { type row int; return int(row(x)) }) }\n"
    before = {"price.go": price.format("int"), "bill.go": bill}
    assert len(_broken(before, {"price.go": price.format("string")})) == 1


WHOLE = "package shop\n\nfunc Price(x int) int { return x }\n\nfunc Keep() {}\n"


SIGNATURES = {
    "a number": ("func Price(x int64) int { return 1 }", "func bill() int { return Price(1) }", False),
    "a reckoned number": ("func Price(x int64) int { return 1 }", "func bill() int { return Price(-(2 + 'a')) }", False),
    "a variable": ("func Price(x int64) int { return 1 }", "func bill(x int) int { return Price(x) }", True),
    "a sum with a variable": ("func Price(x int64) int { return 1 }", "func bill(x int) int { return Price(x + 1) }", True),
    "a number for a text": ("func Price(x string) int { return 1 }", "func bill() int { return Price(1) }", True),
    "a number for a fraction": ("func Price(x float64) int { return 1 }", "func bill() int { return Price(1) }", False),
    "anything": ("func Price(x any) int { return 1 }", "func bill(x int) int { return Price(x) }", False),
    "a number for a named type": ("func Price(x cents) int { return 1 }\n\ntype cents int", "func bill() int { return Price(1) }", False),
    "one more": ("func Price(x, y int) int { return 1 }", "func bill(x int) int { return Price(x) }", True),
    "one more, a number": (
        "func Price(x, y int) int { return 1 }",
        "func two() (int, int) { return 1, 2 }\n\nfunc bill() int { return Price(1) }",
        True,
    ),
    "one result more": ("func Price(x int) (int, error) { return 1, nil }", "func bill(x int) int { return Price(x) }", True),
    "nobody takes the results": ("func Price(x int) (int, error) { return 1, nil }", "func bill(x int) { Price(x) }", False),
    "another result": ("func Price(x int) int64 { return 1 }", "func bill(x int) { _ = Price(x) }", False),
    "any type": ("func Price[T any](x T) T { return x }", "func bill(x int) int { return Price(x) }", False),
    "a constant of another function": (
        "func Price(x int64) int { return 1 }",
        "func bill(x int) int { return Price(x) }\n\nfunc other() int { const x = 1; return x }",
        True,
    ),
    "a constant of its own": ("func Price(x int64) int { return 1 }", "func bill() int { const x = 1; return Price(x) }", False),
    "a constant with a type": ("func Price(x int64) int { return 1 }", "func bill() int { const x int = 1; return Price(x) }", True),
    "a constant of the package": (
        "func Price(x int64) int { return 1 }",
        "const limit = 1\n\nfunc bill() int { return Price(limit) }",
        False,
    ),
    "a parameter named like it": (
        "func Price(x int64) int { return 1 }",
        "const limit = 1\n\nfunc bill(limit int) int { return Price(limit) }",
        True,
    ),
    "a variable of the package": ("func Price(x int64) int { return 1 }", "var limit = 1\n\nfunc bill() int { return Price(limit) }", True),
    "the least of two numbers": ("func Price(x int64) int { return 1 }", "func bill() int { return Price(min(1, 2)) }", False),
    "a length": ("func Price(x int64) int { return 1 }", 'func bill() int { return Price(len("a")) }', True),
    "another one of the name on the line": (
        "func Price(x int64) int { return 1 }",
        "func bill() int { return Price(1) + goods{}.Price(1, 2) }\n\ntype goods struct{}\n\nfunc (goods) Price(a, b int) int { return a }",
        False,
    ),
    "what a call gives": (
        "func Price(x int64) int { return 1 }",
        "func one() int { return 1 }\n\nfunc bill() int { return Price(one()) }",
        True,
    ),
    "what a call gives, to anything": (
        "func Price(x any) int { return 1 }",
        "func one() int { return 1 }\n\nfunc bill() int { return Price(one()) }",
        False,
    ),
    "one shifted by a variable": ("func Price(x int64) int { return 1 }", "func bill(n uint) int { return Price(1 << n) }", False),
    "one shifted by a variable, for a fraction": (
        "func Price(x float64) int { return 1 }",
        "func bill(n uint) int { return Price(1 << n) }",
        True,
    ),
    "a variable that is shifted": ("func Price(x int64) int { return 1 }", "func bill(n int) int { return Price(n << 1) }", True),
    "a number too large": ("func Price(x int8) int { return 1 }", "func bill() int { return Price(256) }", True),
    "a reckoned number too large": ("func Price(x int8) int { return 1 }", "func bill() int { return Price(1<<4*(3+0x5) + 0b1) }", True),
    "the largest that fits": ("func Price(x int8) int { return 1 }", "func bill() int { return Price(1<<7 - 1) }", False),
    "less than nothing": ("func Price(x uint) int { return 1 }", "func bill() int { return Price(-1) }", True),
    "a fraction for a whole number": ("func Price(x int8) int { return 1 }", "func bill() int { return Price(2.0 * 100) }", True),
    "a fraction that is whole": ("func Price(x int8) int { return 1 }", "func bill() int { return Price(2.5 * 4) }", False),
    "beside a comparison": ("func Price(x any) int { return 1 }", "func bill(a int) int { return Price(a) }\n\nvar _ = 1 == 2", False),
    "a letter": ("func Price(x int64) int { return 1 }", "func bill() int { return Price(+'a') }", False),
}


@pytest.mark.parametrize("case", SIGNATURES)
def test_another_signature_breaks_the_calls_that_do_not_fit_it(case: str) -> None:
    """Each as Go says: a constant takes the type that is asked for (Go spec, "Constants", "Assignability")."""
    now, use, breaks = SIGNATURES[case]
    after = {"price.go": WHOLE.replace("func Price(x int) int { return x }\n\n", ""), "moved.go": f"package shop\n\n{now}\n"}
    told = _told(after, {"price.go": WHOLE, "bill.go": f"package shop\n\n{use}\n"})
    assert bool(told) == breaks


#: what it was, what it is, who uses it, whether Go refuses that now
WHOLE_LISTS = {
    "other elements": ("func Price(x ...int) {}", "func Price(x ...int64) {}", "func bill(all []int) { Price(all...) }", True),
    "a list by itself": ("func Price(x ...int) {}", "func Price(x []int) {}", "func bill(all []int) { Price(all...) }", True),
    "anything": ("func Price(x ...int) {}", "func Price(x ...any) {}", "func bill(all []int) { Price(all...) }", True),
    "another word for anything": (
        "func Price(x ...any) {}",
        "func Price(x ...interface{}) int { return 1 }",
        "func bill(all []any) { Price(all...) }",
        False,
    ),
    "another name for the elements": (
        "type sum = int\n\nfunc Price(x ...int) {}",
        "type sum = int\n\nfunc Price(x ...sum) {}",
        "func bill(all []int) { Price(all...) }",
        False,
    ),
    "a list with a name": (
        "func Price(x ...int) {}",
        "func Price(x ...int) int { return 1 }",
        "type row []int\n\nfunc bill(all row) { Price(all...) }",
        False,
    ),
    "nothing": ("func Price(x ...int) {}", "func Price(x ...int64) {}", "func bill() { Price(nil...) }", False),
    "what a call gives": (
        "func Price(x ...int) {}",
        "func Price(x ...int64) {}",
        "func all() []int { return nil }\n\nfunc bill() { Price(all()...) }",
        True,
    ),
    "any type": ("func Price(x ...int) {}", "func Price[T any](x ...T) {}", "func bill(all []int) { Price(all...) }", False),
    "one of any type": ("func Price(x ...int) {}", "func Price[T any](x T) {}", "func bill(all []int) { Price(all...) }", True),
    "one before it": ("func Price(x ...int) {}", "func Price(n int, x ...int) {}", "func bill(all []int) { Price(all...) }", True),
    "none before it": ("func Price(n int, x ...int) {}", "func Price(x ...int) {}", "func bill(all []int) { Price(1, all...) }", True),
    "another one before it": (
        "func Price(n int, x ...int) {}",
        "func Price(n string, x ...int) {}",
        "func bill(all []int) { Price(1, all...) }",
        True,
    ),
    "a number before it": (
        "func Price(n int, x ...int) {}",
        "func Price(n int64, x ...int) {}",
        "func bill(all []int) { Price(1, all...) }",
        False,
    ),
    "through its type": (
        "type Cart struct{}\n\nfunc (Cart) Price(x ...int) {}",
        "type Cart struct{}\n\nfunc (Cart) Price(x ...int64) {}",
        "func bill(c Cart, all []int) { Cart.Price(c, all...) }",
        True,
    ),
    "through its type, that still fits": (
        "type Cart struct{}\n\nfunc (Cart) Price(x ...int) {}",
        "type Cart struct{}\n\nfunc (Cart) Price(x ...int) int { return 1 }",
        "func bill(c Cart, all []int) { Cart.Price(c, all...) }",
        False,
    ),
    "a type now": ("func Price(x ...int) []int { return x }", "type Price []int", "func bill(all []int) { _ = Price(all...) }", True),
    "the language's own min": ("func min(x ...int) int { return 1 }", "", "func bill(all []int) { _ = min(all...) }", True),
    "the language's own append": (
        "func append(a []int, x ...int) []int { return a }",
        "",
        "func bill(all []int) { _ = append(all, all...) }",
        False,
    ),
    "the language's own append, without a list to add to": (
        "func append(x ...int) []int { return x }",
        "",
        "func bill(all []int) { _ = append(all...) }",
        True,
    ),
}


def _refused(case: tuple[str, str, str, bool], moves: bool) -> bool:
    """Whether the review says that the use broke: the declarations change where they stand, or move to another file as well."""
    was, now, use, _breaks = case
    after = {"price.go": "package shop\n", "moved.go": f"package shop\n\n{now}\n"} if moves else {"price.go": f"package shop\n\n{now}\n"}
    found = _reviewed({"price.go": f"package shop\n\n{was}\n", "bill.go": f"package shop\n\n{use}\n"}, after)
    return any(f.rule in ("broken-call", "removed-still-referenced") for f in found)


@pytest.mark.parametrize("moves", [False, True], ids=["stays", "moves"])
@pytest.mark.parametrize("case", WHOLE_LISTS)
def test_a_call_that_hands_on_a_whole_list(case: str, moves: bool) -> None:
    """`Price(all...)` hands on one list as it is, which only `...T` takes (Go spec, "Passing arguments to ... parameters")."""
    assert _refused(WHOLE_LISTS[case], moves) == WHOLE_LISTS[case][3]


CART = "type Cart[T any] struct{ One T }\n\nfunc (Cart[T]) First() (t T) { return }\n\nfunc (Cart[T]) Two() (a, b T) { return }\n\n"
BAG = "type Bag[T any] []T\n\n"
RULE = "type Rule[T any] interface{ Tax() T }\n\ntype Cash struct{}\n\nfunc (Cash) Tax() int { return 2 }\n\n"
#: the same, where a type is a parameter, or comes from one: what stands for it at a call the signature does not say
OPEN_TYPES = {
    "a method of a type with parameters": (
        CART + "func (Cart[T]) Price(x T) {}",
        CART + "func (Cart[T]) Price(x T) int { return 1 }",
        "func bill(c Cart[int], n int) { c.Price(n); c.Price(1) }",
        False,
    ),
    "a plain parameter of such a method": (
        CART + "func (Cart[T]) Price(n int, x T) {}",
        CART + "func (Cart[T]) Price(n int64, x T) {}",
        "func bill(c Cart[int], n int) { c.Price(n, 1) }",
        True,
    ),
    "a plain parameter of a function with a type parameter": (
        "func Price(n int, x int) {}",
        "func Price[T any](n int64, x T) {}",
        "func bill(n int) { Price(n, 1) }",
        True,
    ),
    "a list of any type": ("func Price(x []int) {}", "func Price[T any](x []T) {}", "func bill(all []int) { Price(all) }", False),
    "a type parameter of the method itself": (
        "type Till struct{}\n\nfunc (Till) Price(x int) {}",
        "type Till struct{}\n\nfunc (Till) Price[T any](x T) {}",
        "func bill(t Till, n int) { t.Price(n) }",
        False,
    ),
    "what such a method gives": (
        CART + "func Price(x int) {}",
        CART + "func Price(x int) int { return 1 }",
        "func bill(c Cart[int]) { Price(c.First()) }",
        False,
    ),
    "all that such a method gives": (
        CART + "func Price(a, b int) {}",
        CART + "func Price(a, b int) int { return 1 }",
        "func bill(c Cart[int]) { Price(c.Two()) }",
        False,
    ),
    "a field of such a type": (
        CART + "func Price(x int) {}",
        CART + "func Price(x int) int { return 1 }",
        "func bill(c Cart[int]) { Price(c.One) }",
        False,
    ),
    "a value of such a type": (
        CART + "func Price(c Cart[int]) {}",
        CART + "func Price(c Cart[int]) int { return 1 }",
        "func bill(c Cart[int]) { Price(c) }",
        False,
    ),
    "a value of such a type, of something else": (
        CART + "func Price(c Cart[int]) {}",
        CART + "func Price(c Cart[string]) {}",
        "func bill(c Cart[int]) { Price(c) }",
        True,
    ),
    "what a function of any type gives": (
        "func first[T any](x ...T) (t T) { return }\n\nfunc Price(x int) {}",
        "func first[T any](x ...T) (t T) { return }\n\nfunc Price(x int) int { return 1 }",
        "func bill() { Price(first(1)) }",
        False,
    ),
    "a number that a function of any type gives": (
        "func count[T any](x ...T) int { return 1 }\n\nfunc Price(x int) {}",
        "func count[T any](x ...T) int { return 1 }\n\nfunc Price(x int64) {}",
        "func bill() { Price(count(1)) }",
        True,
    ),
    "inside a function of any type": (
        "func Price(x any) {}",
        "func Price(x any) int { return 1 }",
        "func bill[T any](x T) { Price(x) }",
        False,
    ),
    "made into a type that is there now": (
        CART + "func Price(x any) int { return 1 }",
        CART + "type Price struct{ N int }",
        "type row struct{ N int }\n\nfunc bill(c Cart[row]) { _ = Price(c.First()) }",
        False,
    ),
    "a list type with a parameter, handed on whole": (
        BAG + "func Price(x ...int) {}",
        BAG + "func Price(x ...int) int { return 1 }",
        "func bill(all Bag[int]) { Price(all...) }",
        False,
    ),
    "such a list, for other elements": (
        BAG + "func Price(x ...int) {}",
        BAG + "func Price(x ...int64) {}",
        "func bill(all Bag[int]) { Price(all...) }",
        True,
    ),
    "another name for a list with a parameter": (
        BAG.replace("[]T", "= []T") + "func Price(x ...int) {}",
        BAG.replace("[]T", "= []T") + "func Price(x ...int) int { return 1 }",
        "func bill(all Bag[int]) { Price(all...) }",
        False,
    ),
    "another name for such a list, for other elements": (
        BAG.replace("[]T", "= []T") + "func Price(x ...int) {}",
        BAG.replace("[]T", "= []T") + "func Price(x ...int64) {}",
        "func bill(all Bag[int]) { Price(all...) }",
        True,
    ),
    "such a list for a plain one": (
        BAG + "func Price(x []int, n int) {}",
        BAG + "func Price(x []int, n int) int { return 1 }",
        "func bill(all Bag[int], n int) { Price(all, n) }",
        False,
    ),
    "such a list for a plain one of something else": (
        BAG + "func Price(x []int) {}",
        BAG + "func Price(x []int64) {}",
        "func bill(all Bag[int]) { Price(all) }",
        True,
    ),
    "a plain list for such a one": (
        BAG + "func Price(x []int) {}",
        BAG + "func Price(x Bag[int]) {}",
        "func bill(all []int) { Price(all) }",
        False,
    ),
    "one of such a list": (
        BAG + "func Price(x int) {}",
        BAG + "func Price(x int) int { return 1 }",
        "func bill(all Bag[int]) { Price(all[0]) }",
        False,
    ),
    "one of such a list, for something else": (
        BAG + "func Price(x int) {}",
        BAG + "func Price(x int64) {}",
        "func bill(all Bag[int]) { Price(all[0]) }",
        True,
    ),
    "each of such a list, for something else": (
        BAG + "func Price(x int) {}",
        BAG + "func Price(x int64) {}",
        "func bill(all Bag[int]) { for _, x := range all { Price(x) } }",
        True,
    ),
    "nothing for such a list": (
        BAG + "func Price(x []int) {}",
        BAG + "func Price(x Bag[int]) {}",
        "func bill() { Price(nil) }",
        False,
    ),
    "nothing for a struct with a parameter": (
        CART + "func Price(x []int) {}",
        CART + "func Price(x Cart[int]) {}",
        "func bill() { Price(nil) }",
        True,
    ),
    "a value for an interface with a parameter": (
        RULE + "func Price(x any) {}",
        RULE + "func Price(x Rule[int]) {}",
        "func bill(c Cash) { Price(c) }",
        False,
    ),
    "a number for an interface with a parameter": (
        RULE + "func Price(x any) {}",
        RULE + "func Price(x Rule[int]) {}",
        "func bill() { Price(1) }",
        True,
    ),
    "a value for such an interface, beside a type parameter": (
        RULE + "func Price(x any, n int) {}",
        RULE + "func Price[T any](x Rule[int], n T) {}",
        "func bill(c Cash) { Price(c, 1) }",
        False,
    ),
    "such an interface for one of something else that asks for the same": (
        RULE.replace("Tax() T", "Tax() int") + "func Price(x Rule[string]) {}",
        RULE.replace("Tax() T", "Tax() int") + "func Price(x Rule[int]) {}",
        "func bill(r Rule[string]) { Price(r) }",
        False,
    ),
    "behind a pointer": (
        CART + "func Price(x *Cart[int]) {}",
        CART + "func Price(x *Cart[int]) int { return 1 }",
        "func bill(c Cart[int]) { Price(&c) }",
        False,
    ),
    "behind a pointer, of something else": (
        CART + "func Price(x *Cart[int]) {}",
        CART + "func Price(x *Cart[string]) {}",
        "func bill(c Cart[int]) { Price(&c) }",
        True,
    ),
    "two parameters": (
        "type Box[K comparable, V any] map[K]V\n\n" + "func Price(x map[string][]int) {}",
        "type Box[K comparable, V any] map[K]V\n\n" + "func Price(x map[string][]int) int { return 1 }",
        "func bill(b Box[string, []int]) { Price(b) }",
        False,
    ),
    "two parameters, one of something else": (
        "type Box[K comparable, V any] map[K]V\n\n" + "func Price(x map[string][]int) {}",
        "type Box[K comparable, V any] map[K]V\n\n" + "func Price(x map[string][]int64) {}",
        "func bill(b Box[string, []int]) { Price(b) }",
        True,
    ),
    "another name that takes the second of two": (
        CART + "type Row[K, V any] = Cart[V]\n\n" + "func Price(x Cart[string]) {}",
        CART + "type Row[K, V any] = Cart[V]\n\n" + "func Price(x Cart[string]) int { return 1 }",
        "func bill(r Row[int, string]) { Price(r) }",
        False,
    ),
    "another name that takes none": (
        CART + "type Row[T any] = Cart[int]\n\n" + "func Price(x Cart[int]) {}",
        CART + "type Row[T any] = Cart[int]\n\n" + "func Price(x Row[string]) int { return 1 }",
        "func bill(c Cart[int]) { Price(c) }",
        False,
    ),
    "another name that takes none, for a type of the language": (
        "type Row[T any] = int\n\n" + "func Price(x int) {}",
        "type Row[T any] = int\n\n" + "func Price(x Row[string]) int { return 1 }",
        "func bill(n int) { Price(n) }",
        False,
    ),
    "another name of another name": (
        BAG + "type Row[T any] = Bag[[]T]\n\ntype Rows = Row[int]\n\n" + "func Price(x [][]int) {}",
        BAG + "type Row[T any] = Bag[[]T]\n\ntype Rows = Row[int]\n\n" + "func Price(x [][]int) int { return 1 }",
        "func bill(all Rows) { Price(all) }",
        False,
    ),
    "a type with parameters made of another": (
        BAG + "type Row[T any] Bag[[]T]\n\n" + "func Price(x [][]int) {}",
        BAG + "type Row[T any] Bag[[]T]\n\n" + "func Price(x [][]int) int { return 1 }",
        "func bill(all Row[int]) { Price(all) }",
        False,
    ),
    "a type with parameters made of another, for something else": (
        BAG + "type Row[T any] Bag[[]T]\n\n" + "func Price(x [][]int) {}",
        BAG + "type Row[T any] Bag[[]T]\n\n" + "func Price(x [][]int64) {}",
        "func bill(all Row[int]) { Price(all) }",
        True,
    ),
    "another name for the argument": (
        CART + "type sum = int\n\n" + "func Price(x Cart[int]) {}",
        CART + "type sum = int\n\n" + "func Price(x Cart[int]) int { return 1 }",
        "func bill(c Cart[sum]) { Price(c) }",
        False,
    ),
    "made into a type with a parameter": (
        CART + "func Price[T any](x any) int { return 1 }",
        CART + "type Price[T any] struct{ N T }",
        "type row struct{ N int }\n\nfunc bill(r row) { _ = Price[int](r) }",
        False,
    ),
    "made into a type with a parameter, of something else": (
        CART + "func Price[T any](x any) int { return 1 }",
        CART + "type Price[T any] struct{ N T }",
        "type row struct{ N int }\n\nfunc bill(r row) { _ = Price[string](r) }",
        True,
    ),
    "an interface that names its methods in another order": (
        "func Price(x ...interface{ A(); B() }) {}",
        "func Price(x ...interface{ B(); A() }) int { return 1 }",
        "func bill(all []interface{ A(); B() }) { Price(all...) }",
        False,
    ),
    "an interface with other names for what a method takes": (
        "func Price(x []interface{ A(n int) }) {}",
        "func Price(x []interface{ A(m int) }) int { return 1 }",
        "func bill(all []interface{ A(int) }) { Price(all) }",
        False,
    ),
    "an interface whose method takes something else": (
        "func Price(x []interface{ A(n int) }) {}",
        "func Price(x []interface{ A(n int64) }) {}",
        "func bill(all []interface{ A(int) }) { Price(all) }",
        True,
    ),
    "an interface made of another": (
        "func Price(x []interface{ String() string }) {}",
        "func Price(x []interface{ String() string }) int { return 1 }",
        'import "fmt"\n\nfunc bill(all []interface{ fmt.Stringer }) { Price(all) }',
        False,
    ),
    "an interface that asks for one method more": (
        "func Price(x any) {}",
        "func Price(x interface{ A(); B() }) {}",
        "func bill(x interface{ A() }) { Price(x) }",
        True,
    ),
    "an interface that asks for one method less": (
        "func Price(x any) {}",
        "func Price(x interface{ A() }) {}",
        "func bill(x interface{ A(); B() }) { Price(x) }",
        False,
    ),
    "fields written one by one": (
        "func Price(x ...struct{ A, B int }) {}",
        "func Price(x ...struct{ A int; B int }) int { return 1 }",
        "func bill(all []struct{ A, B int }) { Price(all...) }",
        False,
    ),
    "a struct over several lines": (
        "func Price(x struct{ A, B int }) {}",
        "func Price(x struct{ A, B int }) int { return 1 }",
        "func bill() {\n\tvar x struct {\n\t\tA int // the first\n\t\tB int\n\t}\n\tPrice(x)\n}",
        False,
    ),
    "a field with a tag now": (
        "func Price(x ...struct{ A int }) {}",
        'func Price(x ...struct{ A int `json:"a"` }) {}',
        "func bill(all []struct{ A int }) { Price(all...) }",
        True,
    ),
    "made into a struct with a tag": (
        "func Price(x any) int { return 1 }",
        'type Price struct{ A int `json:"a"` }',
        "type row struct{ A int }\n\nfunc bill(r row) { _ = Price(r) }",
        False,
    ),
    "a length with a name": (
        "const size = 4\n\n" + "func Price(x [size]int) {}",
        "const size = 4\n\n" + "func Price(x [size]int) int { return 1 }",
        "func bill() { Price([4]int{}) }",
        False,
    ),
    "another length": (
        "func Price(x [4]int) {}",
        "func Price(x [5]int) {}",
        "func bill() { Price([4]int{}) }",
        True,
    ),
    "a length with a name in another package": (
        "func Price(x [32]byte) {}",
        "func Price(x [32]byte) int { return 1 }",
        'import "crypto/sha256"\n\nfunc bill(b []byte) { Price(sha256.Sum256(b)) }',
        False,
    ),
    "parentheses around a type": (
        "func Price(x [](func(int))) {}",
        "func Price(x []func(int)) int { return 1 }",
        "func bill(all []func(int)) { Price(all) }",
        False,
    ),
    "a function of any type": (
        "func Price(x []int, f func(int) string) {}",
        "func Price[T, U any](x []T, f func(T) U) {}",
        'func bill(all []int) { Price(all, func(n int) string { return "" }) }',
        False,
    ),
    "a plain function beside a type parameter": (
        "func Price(x []int, f func(int) string) {}",
        "func Price[T any](x []T, f func(int) int) {}",
        'func bill(all []int) { Price(all, func(n int) string { return "" }) }',
        True,
    ),
    "other arguments, an interface that asks for the same": (
        "type Rule[T any] interface{ Ready() bool }\n\n" + "func Price(x Rule[int]) {}",
        "type Rule[T any] interface{ Ready() bool }\n\n" + "func Price(x Rule[string]) {}",
        "func bill(r Rule[int]) { Price(r) }",
        False,
    ),
    "other arguments, an interface that asks for something else": (
        "type Rule[T any] interface{ Read() T }\n\n" + "func Price(x Rule[int]) {}",
        "type Rule[T any] interface{ Read() T }\n\n" + "func Price(x Rule[string]) {}",
        "func bill(r Rule[int]) { Price(r) }",
        True,
    ),
    "other arguments, a struct": (
        "type Rule[T any] struct{ Ready bool }\n\n" + "func Price(x Rule[int]) {}",
        "type Rule[T any] struct{ Ready bool }\n\n" + "func Price(x Rule[string]) {}",
        "func bill(r Rule[int]) { Price(r) }",
        True,
    ),
    "other arguments, another name for one struct": (
        "type Rule[T any] = struct{ Ready bool }\n\n" + "func Price(x Rule[int]) {}",
        "type Rule[T any] = struct{ Ready bool }\n\n" + "func Price(x Rule[string]) {}",
        "func bill(r Rule[int]) { Price(r) }",
        False,
    ),
    "other arguments, another name for a list": (
        "type Rule[T any] = []T\n\n" + "func Price(x Rule[int]) {}",
        "type Rule[T any] = []T\n\n" + "func Price(x Rule[string]) {}",
        "func bill(r Rule[int]) { Price(r) }",
        True,
    ),
    "a type argument in the call": (
        "func Price[T any](x T) {}",
        "func Price[T any](x T) int { return 1 }",
        "func bill() { Price[int](1) }",
        False,
    ),
    "a type argument in the call, and another type": (
        "func Price[T any](x any) {}",
        "func Price[T any](x T) {}",
        "func bill(n int) { Price[int64](n) }",
        True,
    ),
    "a type argument in the call, and no list of it": (
        "func Price[T any](x T) {}",
        "func Price[T any](x []T) {}",
        "func bill() { Price[int](1) }",
        True,
    ),
    "a type argument in the call that nothing takes now": (
        "func Price[T any](x T) {}",
        "func Price(x int) {}",
        "func bill() { Price[int](1) }",
        True,
    ),
    "a type argument before two values": (
        "func Price[T any](x T, n int) {}",
        "func Price[T any](x T, n int) int { return 1 }",
        "func bill() { Price[int](1, 2) }",
        False,
    ),
    "a type argument before two values, one of another type": (
        "func Price[T any](x T, n int) {}",
        "func Price[T any](x T, n string) {}",
        "func bill() { Price[int](1, 2) }",
        True,
    ),
    "a type parameter as the type argument": (
        "func Price[T any](x T, n int) {}",
        "func Price[T any](x T, n string) {}",
        "func bill[T any](x T) { Price[T](x, 2) }",
        True,
    ),
    "a list as the type argument": (
        "func Price[T any](x []T, n int) {}",
        "func Price[T any](x []T, n string) {}",
        "func bill(all [][]int) { Price[[]int](all, 2) }",
        True,
    ),
    "type arguments without a call": (
        "func Price[K, V any](k K, v V) {}",
        "func Price[K, V any](k K, v V) int { return 1 }",
        'func bill() { f := Price[int, string]; f(1, "a") }',
        False,
    ),
    "a type argument of a method": (
        CART + "func (Cart[T]) Price[V any](a T, b V) {}",
        CART + "func (Cart[T]) Price[V any](a T, b V) int { return 1 }",
        'func bill(c Cart[int]) { c.Price[string](1, "a") }',
        False,
    ),
    "a type argument of a method, in another place": (
        CART + "func (Cart[T]) Price[V any](a T, b V) {}",
        CART + "func (Cart[T]) Price[V any](a V, b T) {}",
        'func bill(c Cart[int]) { c.Price[string](1, "a") }',
        True,
    ),
    "a type argument of a method, before one value": (
        "type Till struct{}\n\n" + "func (Till) Price[T any](x T) {}",
        "type Till struct{}\n\n" + "func (Till) Price[T any](x T) int { return 1 }",
        "func bill(t Till) { t.Price[int](1) }",
        False,
    ),
    "a list of functions of that name": (
        "type Till struct{}\n\n" + "func (Till) Price(x int) {}",
        "type Till struct{}\n\n" + "func (Till) Price(x int64) {}",
        "type book struct{ Price []func(int) }\n\nfunc bill(b book, i int) { b.Price[i](1) }",
        False,
    ),
    "made into a type with a parameter, without an argument": (
        CART + "func Price(x any) int { return 1 }",
        CART + "type Price[T any] struct{ N T }",
        "func bill() { _ = Price(1) }",
        True,
    ),
    "made into an array whose length has a name": (
        "const size = 2\n\n" + "func Price(x any) int { return 1 }",
        "const size = 2\n\n" + "type Price [size]int",
        "func bill(x [2]int) { _ = Price(x) }",
        False,
    ),
    "one of an array whose length has a name": (
        "const size = 2\n\n" + "func Price(x int) {}",
        "const size = 2\n\n" + "func Price(x int64) {}",
        "type row [size]int\n\nfunc bill(r row) { Price(r[0]) }",
        True,
    ),
    "a pointer as the type argument": (
        "type N struct{}\n\n" + "func Price[T any](x T, n int) {}",
        "type N struct{}\n\n" + "func Price[T any](x T, n int) int { return 1 }",
        "func bill(x *N) { Price[*N](x, 2) }",
        False,
    ),
    "a pointer as the type argument, one of another type": (
        "type N struct{}\n\n" + "func Price[T any](x T, n int) {}",
        "type N struct{}\n\n" + "func Price[T any](x T, n string) {}",
        "func bill(x *N) { Price[*N](x, 2) }",
        True,
    ),
    "a channel for one that is only read": (
        "func Price(x chan int) {}",
        "func Price(x <-chan int) {}",
        "func bill(x chan int) { Price(x) }",
        False,
    ),
    "a channel for one that is only written": (
        "func Price(x chan int) {}",
        "func Price(x chan<- int) {}",
        "func bill(x chan int) { Price(x) }",
        False,
    ),
    "a channel of something else": (
        "func Price(x chan int) {}",
        "func Price(x <-chan int64) {}",
        "func bill(x chan int) { Price(x) }",
        True,
    ),
    "a channel that is only read, for one that does both": (
        "func Price(x <-chan int) {}",
        "func Price(x chan int) {}",
        "func bill(x <-chan int) { Price(x) }",
        True,
    ),
    "a channel of channels": (
        "func Price(x chan (<-chan int)) {}",
        "func Price(x chan<- chan int) {}",
        "func bill(x chan (<-chan int)) { Price(x) }",
        True,
    ),
    "a field with an empty tag": (
        "func Price(x ...struct{ X int }) {}",
        'func Price(x ...struct{ X int "" }) {}',
        "func bill(all []struct{ X int }) { Price(all...) }",
        False,
    ),
    "a tag in other quotes": (
        'func Price(x ...struct{ X int `json:"x"` }) {}',
        'func Price(x ...struct{ X int "json:\\"x\\"" }) {}',
        'func bill(all []struct{ X int `json:"x"` }) { Price(all...) }',
        False,
    ),
    "another tag": (
        'func Price(x ...struct{ X int `json:"x"` }) {}',
        'func Price(x ...struct{ X int `json:"y"` }) {}',
        'func bill(all []struct{ X int `json:"x"` }) { Price(all...) }',
        True,
    ),
    "a tag with its bytes written out": (  # in Go these two bytes are "é"
        'func Price(x ...struct{ X int `db:"é"` }) {}',
        'func Price(x ...struct{ X int "db:\\"\\xc3\\xa9\\"" }) {}',
        'func bill(all []struct{ X int `db:"é"` }) { Price(all...) }',
        False,
    ),
    "a tag with the number of its character as a byte": (
        'func Price(x ...struct{ X int `db:"é"` }) {}',
        'func Price(x ...struct{ X int "db:\\"\\xe9\\"" }) {}',
        'func bill(all []struct{ X int `db:"é"` }) { Price(all...) }',
        True,
    ),
    "a length in other digits": (
        "func Price(x [16]int) {}",
        "func Price(x [0x1_0]int) int { return 1 }",
        "func bill() { Price([16]int{}) }",
        False,
    ),
    "parentheses around a channel": (
        "func Price(x chan chan int) {}",
        "func Price(x chan (chan int)) int { return 1 }",
        "func bill(x chan chan int) { Price(x) }",
        False,
    ),
    "parentheses that say nothing of an arrow": (
        "func Price(x chan<- (<-chan int)) {}",
        "func Price(x chan<- <-chan int) int { return 1 }",
        "func bill(x chan<- <-chan int) { Price(x) }",
        False,
    ),
}


@pytest.mark.parametrize("moves", [False, True], ids=["stays", "moves"])
@pytest.mark.parametrize("case", OPEN_TYPES)
def test_a_type_that_has_parameters_or_is_one(case: str, moves: bool) -> None:
    assert _refused(OPEN_TYPES[case], moves) == OPEN_TYPES[case][3]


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
    "a method only in a test": (
        {"order.go": ORDER.replace(TOTAL, "").replace("o.Total()", "1"), "help_test.go": f"package shop\n\n{TOTAL}"},
        ["`Order.Total` was moved but 1 reference(s) still use `Total`"],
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
def test_a_use_that_breaks_is_told(case: str) -> None:
    after, titles = BROKEN[case]
    assert _told(after) == titles


def _broken(before: dict[str, str], after: dict[str, str]) -> list[Finding]:
    return [f for f in _reviewed(before, after) if f.rule == "broken-call"]


@pytest.mark.parametrize("case", TOGETHER)
def test_a_call_of_one_that_stays_is_judged_as_it_stands_after_the_change(case: str) -> None:
    before, after, breaks = TOGETHER[case]
    now = {"price.go": "package shop\n\nfunc Price(x int64) int { return 1 }\n", "bill.go": f"package shop\n\n{after}\n"}
    old = {"price.go": "package shop\n\nfunc Price(x int) int { return 1 }\n", "bill.go": f"package shop\n\n{before}\n"}
    assert bool(_broken(old, now)) == breaks


@pytest.mark.parametrize("case", SIGNATURES)
def test_a_function_that_stays_and_gets_another_signature(case: str) -> None:
    now, use, breaks = SIGNATURES[case]
    after = {"price.go": WHOLE.replace("func Price(x int) int { return x }", now)}
    assert bool(_broken({"price.go": WHOLE, "bill.go": f"package shop\n\n{use}\n"}, after)) == breaks


def test_it_names_the_calls_and_both_signatures() -> None:
    before = {
        "price.go": WHOLE,
        "bill.go": "package shop\n\nfunc bill(x int) int {\n\treturn Price(x)\n}\n\nfunc other() int { return Price(2) }\n",
    }
    [found] = _broken(before, {"price.go": WHOLE.replace("Price(x int) int", "Price(x int64) int")})
    assert found.title == "1 call(s) of `Price` no longer match its signature" and [(e.path, e.line) for e in found.evidence] == [
        ("bill.go", 4)
    ]
    assert "`(x int64) int` (was `(x int) int`)" in found.message and (found.path, found.line) == ("price.go", 3)


def test_a_method_and_its_calls_from_another_package() -> None:
    order = "package shop\n\ntype Order struct{}\n\nfunc (o Order) Total() int { return 1 }\n"
    user = 'package till\n\nimport "example.com/shop"\n\nfunc Sum(o shop.Order) int { return o.Total() }\n'
    found = _broken({"order.go": order, "till/till.go": user}, {"order.go": order.replace("Total() int", "Total(tax int) int")})
    assert [f.title for f in found] == ["1 call(s) of `Order.Total` no longer match its signature"]


CART = "package shop\n\ntype Cart struct{}\n\nfunc (Cart) Bill(x int) {}\n"
BY_TYPE = {  # how the method is called through its type -> what Go refuses once it takes an int64
    "a constant": ("Cart.Bill(c, 1)", 0),
    "a value": ("Cart.Bill(c, n)", 1),
    "behind a pointer": ("(*Cart).Bill(&c, 1)", 0),
    "behind a pointer, a value": ("(*Cart).Bill(&c, n)", 1),
    "all from one call": ("Cart.Bill(both())", 1),
    "on a value": ("c.Bill(1)", 0),
    "one of two on a line": ("c.Bill(1); c.Bill(n)", 1),
    "both on a line": ("c.Bill(n); Cart.Bill(c, n)", 2),
    "beside another type's": ("c.Bill(n); Till{}.Bill(n)", 1),
    "by a name of the function's own": ("type Basket = Cart; Basket.Bill(c, 1)", 0),
    "by a name of the function's own, a value": ("type Basket = Cart; Basket.Bill(c, n)", 1),
}


@pytest.mark.parametrize("case", BY_TYPE)
def test_each_call_on_a_line_is_judged_by_itself(case: str) -> None:
    use, refused = BY_TYPE[case]
    more = "type Till struct{}\n\nfunc (Till) Bill(x int) {}\n\nfunc both() (Cart, int) { return Cart{}, 1 }\n"
    bill = f"package shop\n\n{more}\nfunc bill(c Cart, n int) {{ {use} }}\n"
    found = _broken({"cart.go": CART, "bill.go": bill}, {"cart.go": CART.replace("x int", "x int64")})
    assert [f.title for f in found] == ([f"{refused} call(s) of `Cart.Bill` no longer match its signature"] if refused else [])


@pytest.mark.parametrize("alias, cart", [("", "shop.Cart"), ("store ", "store.Cart"), (". ", "Cart")])
def test_a_method_called_through_its_type_from_another_package(alias: str, cart: str) -> None:
    user = f'package till\n\nimport {alias}"example.com/shop"\n\nfunc Sum(c {cart}, n int) {{ {cart}.Bill(c, 1); {cart}.Bill(c, n) }}\n'
    [found] = _broken({"cart.go": CART, "till/till.go": user}, {"cart.go": CART.replace("x int", "x int64")})
    assert found.title == "1 call(s) of `Cart.Bill` no longer match its signature"


SHOP = "package shop\n\ntype Bag[T any] []T\n\ntype Row[K, V any] = Bag[V]\n\n"
FROM_ANOTHER = {  # what the function was, what it is, how another package calls it, whether Go refuses that now
    "a list with a parameter": ("(x ...int) {}", "(x ...int) int { return 1 }", "all shop.Bag[int]", "shop.Price(all...)", False),
    "of something else": ("(x ...int) {}", "(x ...int64) {}", "all shop.Bag[int]", "shop.Price(all...)", True),
    "by another name": ("(x Bag[int]) {}", "(x []int) {}", "all shop.Row[string, int]", "shop.Price(all)", False),
    "by another name, of something else": ("(x Bag[int]) {}", "(x []int64) {}", "all shop.Row[string, int]", "shop.Price(all)", True),
    "a type argument in the call": ("[T any](x T) {}", "[T any](x T) int { return 1 }", "n int", "shop.Price[int](n)", False),
    "a type argument, of something else": ("[T any](x T) {}", "[T any](x []T) {}", "n int", "shop.Price[int](n)", True),
    "a type argument before two values": ("[T any](x T, n int) {}", "[T any](x T, n string) {}", "n int", "shop.Price[int](n, n)", True),
}


@pytest.mark.parametrize("case", FROM_ANOTHER)
def test_a_type_with_parameters_from_another_package(case: str) -> None:
    was, now, given, call, breaks = FROM_ANOTHER[case]
    user = f'package till\n\nimport "example.com/shop"\n\nfunc bill({given}) {{ {call} }}\n'
    before = {"price.go": f"{SHOP}func Price{was}\n", "till/till.go": user}
    assert bool(_broken(before, {"price.go": f"{SHOP}func Price{now}\n"})) == breaks


def test_a_call_that_the_change_wrote_anew_is_asked_as_it_stands() -> None:
    before = {"price.go": WHOLE, "bill.go": "package shop\n\nfunc bill(x int) int { return Price(x) }\n"}
    after = {
        "price.go": WHOLE.replace("Price(x int) int", "Price(x int64, y int) int"),
        "bill.go": "package shop\n\nfunc bill(x int64) int { return Price(x, 1) }\n",
    }
    assert _broken(before, after) == []
    after["bill.go"] = "package shop\n\nfunc bill(x int64) int { return Price(x + 1) }\n"
    assert _broken(before, after)


LOGS = {  # what is imported and taken before, and after, who calls it, whether Go refuses that now
    "one that is not here, an interface": (
        '"github.com/go-kit/log"',
        "log.Logger, x int",
        None,
        "log.Logger",
        "func bill() { Price(nil) }",
        False,
    ),
    "one that says its name in a part": (
        '"github.com/acme/go-log/v3"',
        "log.Logger, x int",
        None,
        "log.Logger",
        "func bill() { Price(nil) }",
        False,
    ),
    "one that moved and left an alias": (
        '"github.com/go-kit/kit/log"',
        "log.Logger",
        '"github.com/go-kit/log"',
        "log.Logger",
        'import "github.com/go-kit/kit/log"\n\nfunc bill(l log.Logger) { Price(l) }',
        False,
    ),
    "Go's own, and then one of the project": (
        'std "log"',
        "*std.Logger",
        '"example.com/shop/log"',
        "*log.Logger",
        'import "log"\n\nfunc bill(l *log.Logger) { Price(l) }',
        True,
    ),
}


@pytest.mark.parametrize("case", LOGS)
def test_a_package_is_known_by_its_path_not_by_its_name(case: str) -> None:
    """Go spec, "Type identity": a type with a name is another one than all others, and an alias is none of its own."""
    at, takes, at_now, takes_now, user, breaks = LOGS[case]
    before = {
        "price.go": f"package shop\n\nimport {at}\n\nfunc Price(l {takes}) {{}}\n",
        "bill.go": f"package shop\n\n{user}\n",
        "log/log.go": "package log\n\ntype Logger struct{}\n",
    }
    after = {"price.go": f"package shop\n\nimport {at_now or at}\n\nfunc Price(l {takes_now}) {{}}\n"}
    assert bool(_broken(before, after)) == breaks


def test_a_new_name_for_a_parameter_breaks_nothing() -> None:
    before = {"price.go": WHOLE, "bill.go": "package shop\n\nfunc bill(x int) int { return Price(x) }\n"}
    assert (
        _broken(before, {"price.go": WHOLE.replace("Price(x int) int { return x }", "Price(cents int) (sum int) { return cents }")}) == []
    )


@pytest.mark.parametrize(
    ("after", "line"),
    [
        ({"bill.go": USER.replace("func bill", "func invoice")}, "bill.go:3"),
        ({"bill.go": None, "invoice.go": USER}, "invoice.go:3"),
        ({"bill.go": "package shop\n", "invoice.go": "package shop\n\n// bills\n" + USER.partition("\n\n")[2]}, "invoice.go:4"),
    ],
    ids=["renamed", "in a renamed file", "moved"],
)
def test_a_caller_that_changed_its_name_or_place(after: dict[str, str | None], line: str) -> None:
    lost = {"order.go": ORDER.replace(PRICE, "")}
    [found] = _findings(lost | after)
    assert (found.symbol, found.severity) == ("order.go:Price:Function", "error")
    assert line in {f"{e.path}:{e.line}" for e in found.evidence}


def test_a_function_that_was_renamed_and_calls_its_old_name() -> None:
    walk = "package shop\n\nfunc fib(n int) int {\n\tif n < 2 {\n\t\treturn n\n\t}\n\treturn fib(n-1) + fib(n-2)\n}\n"
    [found] = _findings({"fib.go": walk.replace("func fib", "func sum")}, {"fib.go": walk})
    assert [(e.path, e.line) for e in found.evidence] == [("fib.go", 7)]
    assert found.severity == "error"


PARAMS = """package shop

type Context struct{}

func (c *Context) Param(key string) string { return key }

type Other struct{}

func (o Other) Param(key string) string { return key }
"""
MIXED = "package shop\n\nfunc mixed(c *Context, o Other, key string) string {\n\treturn %s\n}\n"


@pytest.mark.parametrize("edited", [True, False], ids=["an edited line", "a line as it was"])
@pytest.mark.parametrize(
    ("call", "told"),
    [
        ("c.Param(key) + o.Param(key)", True),
        ("o.Param(key) + c.Param(key)", True),
        ('o.Param("é") + c.Param(key) + o.Param(key)', True),
        ("o.Param(key) + o.Param(key)", False),
    ],
    ids=["before it", "behind it", "between two", "the other alone"],
)
def test_a_method_of_that_name_on_another_type_beside_it(call: str, told: bool, edited: bool) -> None:
    """Each call on a line is one of its own: Go refuses the one and takes the other."""
    before = {"params.go": PARAMS, "mixed.go": MIXED % ("c.Param(key)" if edited else call)}
    found = _findings({"params.go": PARAMS.replace("(c *Context) Param", "(c *Context) Value"), "mixed.go": MIXED % call}, before)
    assert [(e.path, e.line) for f in found for e in f.evidence] == ([("mixed.go", 4)] if told else [])
