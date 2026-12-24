"""An expression may be as long and as deep as it likes: each `+`, call and pair of parentheses holds what stands before or inside it.

protoc-gen-go writes the description of a file as one text, a sum with a term for each line: 1,655 of them in temporalio/api-go's
`request_response.pb.go`. Python gives up at 1,000 calls inside each other, and with it the build ended."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.go_fixture import link_module

CART = """package app

type Cart struct {
	next *Cart
	rows []Cart
}

func (c *Cart) Add(n int) *Cart { return c }

func (c *Cart) With(f func(*Cart)) *Cart { return c }

func same[T any](t T) T { return t }

func id(n int) int { return n }
"""


def _sum(terms: int) -> str:
    return '"" +\n\t' + " +\n\t".join(['"abc"'] * terms)


@pytest.mark.parametrize(
    "code",
    [
        f"const raw = {_sum(5_000)}\n\nfunc f(c *Cart) {{ c.Add(len(raw)) }}",
        f"const raw = {_sum(20_000)}\n\nfunc f(c *Cart) {{ c.Add(len(raw)) }}",
        f"var raw = {_sum(20_000)}\n\nfunc f(c *Cart) {{ c.Add(len(raw)) }}",
        f"func f(c *Cart) {{\n\traw := {_sum(5_000)}\n\tc.Add(len(raw))\n}}",
        "func f(c *Cart) { c.Add(" + "(1 + " * 3_000 + "1" + ")" * 3_000 + ") }",
        "func f(c *Cart) { c" + ".Add(1)" * 1_500 + " }",
        "func f(c *Cart) { c" + ".With(func(d *Cart) { d.Add(1) })" * 1_500 + " }",
        "func f(c *Cart) { c" + ".next" * 3_000 + ".Add(1) }",
        "func f(c *Cart) { c" + ".rows[0]" * 3_000 + ".Add(1) }",
        "func f(c *Cart) { c.Add(" + "id(" * 3_000 + "1" + ")" * 3_000 + ") }",
        "func f(c *Cart) { " + "same(" * 3_000 + "c" + ")" * 3_000 + ".Add(1) }",
        "func f(c *Cart) { " + "(" * 3_000 + "c" + ")" * 3_000 + ".Add(1) }",
        "func f(c *Cart) { (" + "*&" * 3_000 + "c).Add(1) }",
    ],
    ids=[
        "a constant of 5,000 lines", "one of 20,000", "a variable of 20,000", "one in a function", "sums in sums", "a chain of calls",
        "a chain with functions", "a chain of fields", "a chain of indexes", "calls in calls", "generic calls in calls", "parentheses", "pointers",
    ],
)  # fmt: skip
def test_the_call_beside_or_behind_it_has_its_link(tmp_path: Path, code: str) -> None:
    graph = link_module(tmp_path, {"cart.go": CART, "use.go": f"package app\n\n{code}\n"})
    assert "cart.go:Cart.Add" in graph.calls("use.go:f")


def test_what_a_name_means_after_it_is_declared_again_is_read_again(tmp_path: Path) -> None:
    """What an expression gives is kept while no name is declared, no longer."""
    code = "func f(c *Cart, s Shop) {\n\tc.next.Add(1)\n\t{\n\t\tc := s\n\t\tc.next.Add(1)\n\t}\n\tc.next.Add(1)\n}"
    shop = "type Till struct{}\n\nfunc (Till) Add(n int) {}\n\ntype Shop struct{ next Till }\n\n"
    graph = link_module(tmp_path, {"cart.go": CART, "use.go": f"package app\n\n{shop}{code}\n"})
    assert graph.calls("use.go:f") == ["cart.go:Cart.Add", "use.go:Till.Add", "cart.go:Cart.Add"]
