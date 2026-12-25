"""resolve_symbol, one rule per test: which typed name resolves to one node, and what the caller is told otherwise."""

from __future__ import annotations

from typing import Any

import pytest

from code_intel.constants import ASIDE_KINDS
from code_intel.db import among
from code_intel.mcp.resolve import Resolution, resolve_symbol
from code_intel.mcp.serving import ServingGraph
from search.symbols import SymbolEntry, SymbolIndex


def entry(node_id: str, *, test: bool = False, line: int | None = 1) -> SymbolEntry:
    path, key, kind = node_id.rsplit(":", 2)
    return SymbolEntry(node_id, key.rsplit(".", 1)[-1], key, kind, path, line, line, "", test)


class Adapter:
    """A database stand-in: knows some ids, answers the name query from ``rows``, has no field, and records what else it was asked."""

    def __init__(self, known: tuple[str, ...] = (), rows: list[str] | None = None) -> None:
        self.known, self.rows, self.asked = set(known), rows or [], []

    def find_node(self, node_id: str) -> tuple | None:
        self.asked.append(("find_node", node_id))
        return (node_id,) if node_id in self.known else None

    def query(self, sql: str, params: dict[str, Any]) -> list[list[str]]:
        if "fields" in params:
            return []
        self.asked.append(("query", sql, params))
        return [[r] for r in self.rows]


class Serving(ServingGraph):
    """A serving-graph stand-in: only ``find_node`` and ``named``, and no field."""

    def __init__(self, named: list[str]) -> None:  # no database
        self._named, self.asked = named, []

    def find_node(self, node_id: str) -> None:
        return None

    def named(self, name: str) -> list[str]:
        self.asked.append(name)
        return list(self._named)

    def fields(self, name: str) -> list[str]:
        return []


def index(*entries: SymbolEntry) -> SymbolIndex:
    return SymbolIndex(entries)


# ---------------------------------------------------------------------------------------------------- the input


@pytest.mark.parametrize("arg", ["", "   ", "``", "()", "' '"])
def test_nothing_to_look_up_asks_for_a_name_and_looks_nothing_up(arg: str) -> None:
    adapter = Adapter()
    assert resolve_symbol(arg, adapter, None) == Resolution(None, "Give a symbol name (e.g. `Cart.add_item`) or an id from search.")
    assert adapter.asked == []


def test_a_full_id_is_used_as_is_before_any_name_lookup() -> None:
    adapter = Adapter(known=("shop/cart.py:Cart:Class",))
    symbols = index(entry("shop/cart.py:Cart:Class"), entry("other.py:Cart:Class"))
    assert resolve_symbol("shop/cart.py:Cart:Class", adapter, symbols) == Resolution("shop/cart.py:Cart:Class")


def test_a_wrapped_full_id_resolves_to_the_bare_id() -> None:
    adapter = Adapter(known=("shop/cart.py:Cart:Class",))
    assert resolve_symbol(" `shop/cart.py:Cart:Class` ", adapter, None) == Resolution("shop/cart.py:Cart:Class")


def test_a_wrapped_name_with_a_clear_best_resolves_as_if_typed_bare() -> None:
    symbols = index(entry("shop/cart.py:Cart:Class"), entry("shop/cart.py:Order.Cart:Method"))
    assert resolve_symbol(" `Cart()` ", Adapter(), symbols) == resolve_symbol("Cart", Adapter(), symbols)


def test_a_wrapped_ambiguous_name_is_listed_under_its_cleaned_name() -> None:
    symbols = index(entry("a.py:total:Function"), entry("b.py:total:Function"))
    assert resolve_symbol("`total()`", Adapter(), symbols).message.startswith("`total` names 2 symbols.")


def test_wrapping_is_stripped_before_lookup() -> None:
    adapter = Adapter()
    resolve_symbol(" `Cart.add_item()` ", adapter, index(entry("shop/cart.py:Cart.add_item:Method")))
    assert adapter.asked == [("find_node", "Cart.add_item")]


# ---------------------------------------------------------------------------------------------------- with a symbol index


def test_no_symbol_of_that_name_says_so() -> None:
    assert resolve_symbol("ghost", Adapter(), index(entry("a.py:real:Function"))) == Resolution(
        None, "No symbol named `ghost`. Use search to find it by words or a pasted line."
    )


def test_the_not_found_message_names_the_cleaned_name() -> None:
    assert resolve_symbol(" `ghost()` ", Adapter(), index(entry("a.py:real:Function"))).message.startswith("No symbol named `ghost`.")


def test_one_symbol_of_that_name_resolves_silently() -> None:
    assert resolve_symbol("total", Adapter(), index(entry("a.py:total:Function"))) == Resolution("a.py:total:Function")


def test_files_are_never_candidates() -> None:
    symbols = index(entry("pkg/cart.py:cart:Function"), entry("cart:cart:File"))
    assert resolve_symbol("cart", Adapter(), symbols) == Resolution("pkg/cart.py:cart:Function")


def test_a_clear_best_resolves_with_the_others_named() -> None:
    symbols = index(entry("shop/cart.py:Cart:Class"), entry("shop/cart.py:Order.Cart:Method", line=None))
    assert resolve_symbol("Cart", Adapter(), symbols) == Resolution(
        "shop/cart.py:Cart:Class",
        "`Cart` resolved to `shop/cart.py:Cart:Class` [shop/cart.py:1]. Also named `Cart`: "
        "`shop/cart.py:Order.Cart:Method` [shop/cart.py]\n\n",
        ["shop/cart.py:Cart:Class", "shop/cart.py:Order.Cart:Method"],
    )


def test_the_note_names_at_most_eight_others_then_counts_the_rest() -> None:
    symbols = index(entry("a.py:run:Function"), *(entry(f"m{i}.py:C{i}.run:Method") for i in range(10)))
    out = resolve_symbol("run", Adapter(), symbols)
    assert out.node_id == "a.py:run:Function" and len(out.candidates) == 11
    assert out.message.count("`m") == 8 and out.message.endswith(" (+2 more)\n\n")


def test_a_class_dot_method_name_is_case_exact_by_its_key() -> None:
    symbols = index(entry("a.py:Cart.run:Method"), entry("c.py:cart.run:Function"))
    assert resolve_symbol("Cart.run", Adapter(), symbols).node_id == "a.py:Cart.run:Method"


def test_a_symbol_on_line_zero_shows_the_zero() -> None:
    symbols = index(entry("a.py:go:Function", line=0), entry("b.py:go:Function", line=0))
    assert "`a.py:go:Function` [a.py:0]" in resolve_symbol("go", Adapter(), symbols).message


def test_two_of_the_same_kind_are_ambiguous() -> None:
    symbols = index(entry("a.py:total:Function"), entry("b.py:total:Function", line=7))
    assert resolve_symbol("total", Adapter(), symbols) == Resolution(
        None,
        "`total` names 2 symbols. Call again with one of these ids:\n\n"
        "1. `a.py:total:Function` [a.py:1]\n2. `b.py:total:Function` [b.py:7]",
        ["a.py:total:Function", "b.py:total:Function"],
    )


def test_a_best_that_is_not_case_exact_is_ambiguous() -> None:
    symbols = index(entry("a.py:Total:Class"), entry("b.py:TOTAL:Constant"))
    assert resolve_symbol("total", Adapter(), symbols).node_id is None


def test_a_best_that_is_a_test_is_ambiguous() -> None:
    symbols = index(entry("t.py:check:Function", test=True), entry("t2.py:check:Method", test=True))
    assert resolve_symbol("check", Adapter(), symbols).node_id is None


def test_a_case_exact_definition_beats_a_case_blind_one_of_a_higher_kind() -> None:
    symbols = index(entry("a.py:Cart.total:Method"), entry("b.py:TOTAL:Constant"), entry("c.py:Total:Class"))
    assert resolve_symbol("total", Adapter(), symbols).node_id == "a.py:Cart.total:Method"


def test_exactly_eight_candidates_are_all_listed_with_no_count() -> None:
    out = resolve_symbol("go", Adapter(), index(*(entry(f"m{i}.py:go:Function") for i in range(8))))
    assert out.message.splitlines()[-1] == "8. `m7.py:go:Function` [m7.py:1]"


def test_the_ambiguous_list_shows_eight_then_counts_the_rest() -> None:
    symbols = index(*(entry(f"m{i}.py:go:Function") for i in range(11)))
    out = resolve_symbol("go", Adapter(), symbols)
    assert out.node_id is None and len(out.candidates) == 11
    assert out.message.splitlines()[-2:] == ["8. `m7.py:go:Function` [m7.py:1]", "(+3 more)"]


def test_with_an_index_the_serving_graph_is_not_asked_for_names() -> None:
    graph = Serving(["a.py:Cart:Function", "b.py:Cart:Function"])
    out = resolve_symbol("Cart", graph, index(entry("z.py:Cart:Class"), entry("a.py:Order.Cart:Method")))
    assert graph.asked == [] and out.node_id == "z.py:Cart:Class"


def test_with_an_index_a_name_it_lacks_is_not_looked_up_in_the_database() -> None:
    adapter = Adapter(rows=["p.py:ghost:Process"])
    out = resolve_symbol("ghost", adapter, index(entry("a.py:real:Function")))
    assert out.node_id is None and adapter.asked == [("find_node", "ghost")]


def test_the_index_lists_every_candidate_past_fifty() -> None:
    out = resolve_symbol("go", Adapter(), index(*(entry(f"m{i:02}.py:go:Function") for i in range(60))))
    assert len(out.candidates) == 60 and out.message.endswith("\n(+52 more)")


def test_a_tie_for_first_is_ambiguous_even_when_a_later_candidate_ranks_lower() -> None:
    symbols = index(entry("a.py:go:Function"), entry("b.py:go:Function"), entry("c.py:C.go:Method"))
    assert resolve_symbol("go", Adapter(), symbols).node_id is None


def test_a_definition_beats_a_test_of_the_same_kind() -> None:
    symbols = index(entry("a.py:go:Function"), entry("tests/test_a.py:go:Function", test=True))
    assert resolve_symbol("go", Adapter(), symbols).node_id == "a.py:go:Function"


def test_the_note_separates_the_others_with_commas() -> None:
    symbols = index(entry("a.py:run:Function"), entry("b.py:B.run:Method"), entry("c.py:C.run:Method"))
    assert resolve_symbol("run", Adapter(), symbols).message == (
        "`run` resolved to `a.py:run:Function` [a.py:1]. Also named `run`: `b.py:B.run:Method` [b.py:1], `c.py:C.run:Method` [c.py:1]\n\n"
    )


def test_the_ambiguous_list_says_how_many_in_all() -> None:
    out = resolve_symbol("go", Adapter(), index(*(entry(f"m{i}.py:go:Function") for i in range(11))))
    assert out.message.startswith("`go` names 11 symbols.")


def test_a_reference_shows_the_start_line() -> None:
    symbols = index(SymbolEntry("a.py:go:Function", "go", "go", "Function", "a.py", 3, 9, "", False), entry("b.py:go:Function"))
    assert "`a.py:go:Function` [a.py:3]" in resolve_symbol("go", Adapter(), symbols).message


# ---------------------------------------------------------------------------------------------------- groups beside definitions


def group(node_id: str, name: str, kind: str = "Process") -> SymbolEntry:
    return SymbolEntry(node_id, name, name, kind, "", None, None, "", False)


def test_a_clear_best_that_shares_its_name_with_a_group_names_the_group_after_the_note() -> None:
    symbols = index(entry("a.py:checkout:Function"), entry("b.py:C.checkout:Method"), group("process:a.py:checkout:Function", "checkout"))
    message = resolve_symbol("checkout", Adapter(), symbols).message
    assert message.endswith(
        "Also named `checkout`: `b.py:C.checkout:Method` [b.py:1]\n\n"
        "`checkout` also names 1 group(s): `process:a.py:checkout:Function`. Pass one's id for it.\n\n"
    )


def test_an_ambiguous_list_includes_the_groups_after_the_definitions() -> None:
    symbols = index(entry("a.py:go:Function"), entry("b.py:go:Function"), group("community:1", "go", "Community"))
    out = resolve_symbol("go", Adapter(), symbols)
    assert out.node_id is None and out.candidates == ["a.py:go:Function", "b.py:go:Function", "community:1"]


def test_the_group_line_counts_every_group_but_names_eight() -> None:
    groups = [group(f"process:p{i}.py:go:Function", "go") for i in range(10)]
    message = resolve_symbol("go", Adapter(), index(entry("a.py:go:Function"), *groups)).message
    assert message.startswith("`go` also names 10 group(s): ") and message.count("`process:") == 8


# ---------------------------------------------------------------------------------------------------- without a symbol index


def test_without_an_index_the_serving_graph_names_the_candidates_and_none_is_preferred() -> None:
    graph = Serving(["a.py:Cart:Class", "b.py:Cart.run:Method"])
    out = resolve_symbol("Cart", graph, None)
    assert graph.asked == ["Cart"]
    assert out == Resolution(
        None,
        "`Cart` names 2 symbols. Call again with one of these ids:\n\n1. `a.py:Cart:Class`\n2. `b.py:Cart.run:Method`",
        ["a.py:Cart:Class", "b.py:Cart.run:Method"],
    )


def test_without_an_index_one_serving_graph_match_resolves() -> None:
    assert resolve_symbol("Cart", Serving(["a.py:Cart:Class"]), None) == Resolution("a.py:Cart:Class")


def test_without_an_index_the_database_is_asked_for_the_name_as_typed() -> None:
    adapter = Adapter(rows=["a.py:Total:Function"])
    assert resolve_symbol("Total", adapter, None) == Resolution("a.py:Total:Function")
    assert adapter.asked[1] == (
        "query",
        f"SELECT id FROM CodeNode WHERE name = :q AND kind NOT {among('left_out')} ORDER BY id",
        {"q": "Total", "left_out": ["File", *ASIDE_KINDS]},
    )


def test_without_an_index_the_cleaned_name_is_looked_up() -> None:
    graph = Serving(["a.py:Cart:Class"])
    assert resolve_symbol(" `Cart()` ", graph, None) == Resolution("a.py:Cart:Class") and graph.asked == ["Cart"]
    adapter = Adapter(rows=["a.py:Cart:Class"])
    resolve_symbol(" `Cart()` ", adapter, None)
    assert adapter.asked[1][2]["q"] == "Cart"


def test_without_an_index_nothing_found_says_so() -> None:
    assert resolve_symbol("ghost", Adapter(), None).message.startswith("No symbol named `ghost`.")
