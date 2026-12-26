"""A review by a model: where Go code hands a value over as an interface that its type does not satisfy any more, in the list that the model reads. Go's own compiler
said for each place here that it refuses it."""

from __future__ import annotations

import re

import pytest

from code_intel.tests.test_review_start import _listed

pytest.importorskip("tree_sitter_go")

GOES = "func (o Order) Total() int { return o.N }\n"
ASKS = "type Totaler interface{ Total() int }"
SHOP = f"""package shop

import "io"

type Order struct{{ N int }}

{GOES}
func NewOrder() Order {{ return Order{{}} }}

type Closer interface{{ Shut() error }}
{ASKS}
type Other struct{{}}

func (Other) Total() int {{ return 1 }}
func NewOther() Other    {{ return Other{{}} }}

func Print(t Totaler) int             {{ return t.Total() }}
func PrintAll(ts ...Totaler) int      {{ return len(ts) }}
func Sum[T Totaler](ts []T) int       {{ return len(ts) }}
func Pair[A any, T Totaler](A, T) int {{ return 1 }}

type Box[T Totaler] struct{{ In T }}

var _ io.Reader
"""
#: Each below `package use` and the import of the shop; `!` at the end of a line says that Go refuses it once `Order` lacks what `Totaler` asks for.
PLACES = {
    "assigned": "func F(o shop.Order) shop.Totaler {\n\tvar t shop.Totaler = o !\n\treturn t\n}",
    "handed over": "func F(o shop.Order) int { return shop.Print(o) } !",
    "handed over from a call": "func F() int { return shop.Print(shop.NewOrder()) } !",
    "returned": "func F(o shop.Order) shop.Totaler { return o } !",
    "a proof at the top": "var _ shop.Totaler = shop.Order{} !\nvar _ shop.Totaler = (*shop.Order)(nil) !",
    "a field of a literal": "type Cart struct{ T shop.Totaler }\n\nfunc F(o shop.Order) Cart { return Cart{T: o} } !",
    "in a list": "func F(o shop.Order) []shop.Totaler { return []shop.Totaler{o} } !",
    "in a map": 'func F(o shop.Order) map[string]shop.Totaler {\n\treturn map[string]shop.Totaler{"a": o} !\n}',
    "sent": "func F(c chan shop.Totaler, o shop.Order) { c <- o } !",
    "converted": "func F(o shop.Order) shop.Totaler { return shop.Totaler(o) } !",
    "asserted": "func F(t shop.Totaler) shop.Order { return t.(shop.Order) } !",
    "a case for the interface": "func F(t shop.Totaler) int {\n\tswitch t.(type) {\n\tcase shop.Order: !\n\t\treturn 1\n\t}\n\treturn 0\n}",
    "compared": "func F(t shop.Totaler, o shop.Order) bool { return t == o } !",
    "compared, the other way round": "func F(t shop.Totaler, o *shop.Order) bool { return o != t } !",
    "appended": "func F(ts []shop.Totaler, o shop.Order) []shop.Totaler { return append(ts, o) } !",
    "one of many arguments": "func F(o shop.Order) int { return shop.PrintAll(shop.Other{}, o) } !",
    "after one that has it": "func F(o shop.Order, a shop.Other) int {\n\tn := shop.Print(a)\n\treturn n + shop.Print(o) !\n}",
    "assigned to a field": "type Cart struct{ T shop.Totaler }\n\nfunc F(c *Cart, o shop.Order) { c.T = o } !",
    "embedded, handed over": "type Big struct{ shop.Order }\n\nfunc F(b Big) int { return shop.Print(b) } !",
    "to a function of a list": (
        "type Handler = func(shop.Totaler) error\n\ntype Route struct{ all []Handler }\n\nfunc F(r *Route, o *shop.Order) error { return r.all[0](o) } !"
    ),
    "the second type argument": "func F(o shop.Order) int { return shop.Pair(1, o) } !",
    "a type argument of a call": "func F(all []shop.Order) int { return shop.Sum[shop.Order](all) } !",
    "a generic type of it": "type B = shop.Box[shop.Order] !",
    "a literal of a generic type": "func F(o shop.Order) any { return shop.Box[shop.Order]{In: o} } !",
}
GOES_ON = {
    "embedded, with one of its own": "type Big struct{ shop.Order }\n\nfunc (Big) Total() int { return 2 }\nfunc F(b Big) int { return shop.Print(b) }",
    "an interface that asks for nothing": "func F(o shop.Order) interface{} { return o }",
    "the interface itself": "func F(t shop.Totaler) int { return shop.Print(t) }",
    "a type of the same name": "type Order struct{}\n\nfunc (Order) Total() int { return 1 }\nfunc F(o Order) int { return shop.Print(o) }",
}
HANDED = "`shop.Order` is handed over as `shop.Totaler`, and has no `{}` as that asks for now"
NEW = "does not fit `Totaler.Shut` any more: it is new, and what this hands over has no such method: `Order`"
#: what the change does to the shop -> how a place is told that hands over an `Order`. What an interface asks for itself is a symbol, and `diff-impact` judges it.
EDITS = {
    "the type loses the method": ((GOES, ""), HANDED.format("Total")),
    "the interface asks for one more itself": ((ASKS, "type Totaler interface{ Total() int; Shut() error }"), NEW),
    "the interface embeds one more of the project": ((ASKS, "type Totaler interface{ Closer; Total() int }"), HANDED.format("Shut")),
    "the interface embeds one more of the library": ((ASKS, "type Totaler interface{ io.Closer; Total() int }"), HANDED.format("Close")),
}


def project(edit: str) -> tuple[dict[str, str], dict[str, str], set[tuple[str, int]]]:
    """The files before and after an edit, and the lines that Go refuses then. What goes on when `Order` loses its method does not when the interface asks
    for one more: the two that hand on another type with a `Total` are left out there."""
    (old, new), _says = EDITS[edit]
    files, refused = {"go.mod": "module tiny\n\ngo 1.24\n", "shop/shop.go": SHOP}, set[tuple[str, int]]()
    loses = edit == "the type loses the method"
    goes_on = [use for use in GOES_ON.values() if loses or "Total() int {" not in use]
    for n, use in enumerate([*PLACES.values(), *goes_on]):
        lines = f'package use\n\nimport "tiny/shop"\n\n{use}\n'.split("\n")
        for path in (f"u{n}/use.go", f"t{n}/use_test.go"):
            files[path] = "\n".join(line.removesuffix(" !") for line in lines)
            refused |= {(path, i) for i, line in enumerate(lines, 1) if line.endswith(" !")}
            if not loses and "shop.Print(a)" in use:  # `Other` does not have it either
                refused.add((path, 6))
        if loses and n < len(PLACES):
            files[f"o{n}/use.go"] = re.sub(r"\b(shop\.(?:New)?)Order\b", r"\1Other", files[f"u{n}/use.go"])
    return files, files | {"shop/shop.go": SHOP.replace(old, new)}, refused


def _lines(rows: list[str]) -> set[tuple[str, int]]:
    said = re.findall(r"(?<![\w/])([\w/]+\.go):(\d+(?:, \d+)*)", "\n".join(rows))
    return {(path, int(n)) for path, some in said for n in some.split(", ")}


@pytest.mark.parametrize("edit", EDITS)
def test_every_place_that_hands_it_over_stands_in_the_list_and_no_other(git_repo, edit: str) -> None:
    before, after, refused = project(edit)
    repo = git_repo("tiny")
    for path, text in before.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("shop/shop.go", after["shop/shop.go"])
    repo.commit("after")
    rows = _listed(repo)
    assert _lines(rows) == refused
    assert any(row.partition(". ")[2].startswith(EDITS[edit][1]) for row in rows)


def test_two_types_of_one_name_in_one_function_are_each_named(git_repo) -> None:
    """The graph has one link for both, from the function to the method that is asked for now, and each place says which `Order` stands there."""
    sales = "package sales\n\ntype Order struct{}\n\nfunc (Order) Total() int { return 2 }\n"
    body = "func F(a shop.Order, b sales.Order) int {\n\tn := shop.Print(a)\n\treturn n + shop.Print(b)\n}\n"
    use = f'package use\n\nimport (\n\t"tiny/sales"\n\t"tiny/shop"\n)\n\n{body}'
    repo = git_repo("tiny")
    for path, text in {"go.mod": "module tiny\n\ngo 1.24\n", "shop/shop.go": SHOP, "sales/sales.go": sales, "use/use.go": use}.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("shop/shop.go", SHOP.replace(*EDITS["the interface embeds one more of the project"][0]))
    repo.commit("after")
    named = {at: row.partition(". ")[2].partition(" is handed over")[0] for row in _listed(repo) for at in _lines([row])}
    assert named == {("use/use.go", 9): "`shop.Order`", ("use/use.go", 10): "`sales.Order`"}


def test_a_place_that_did_not_fit_before_is_not_of_this_change(git_repo) -> None:
    """And an interface of the library that a type fits no more, by a method with other results."""
    shop = "package shop\n\ntype File struct{}\n\nfunc (File) Close() error { return nil }\n\ntype Mine interface{ Never() }\n"
    use = 'package shop\n\nimport "io"\n\nfunc F(f File) Mine { return f }\n\nfunc G(f File) io.Closer { return f }\n'
    repo = git_repo("tiny")
    for path, text in {"go.mod": "module tiny\n\ngo 1.24\n", "shop.go": shop, "use.go": use}.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("shop.go", shop.replace("Close() error { return nil }", "Close() {}"))
    repo.commit("after")
    assert _lines(_listed(repo)) == {("use.go", 7)}
