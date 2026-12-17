"""How ``span`` finds a span name and words its reply: the match tiers, which symbol a site belongs to, and the cuts.

The lookup tests share one fixture repo, built through the real pipeline into a graph. The reply tests format
``SpanResult`` values directly.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.spans import SpanMatch, SpanResult, SpanSite, find_span, format_span
from code_intel.db import KuzuAdapter
from code_intel.tests.graph_fixture import build_python_graph

OTHER_DECORATORS = 19  # the span decorator, 19 more, then the def: 20 lines below the span (the last line that counts)
ORDERS = (
    "from opentelemetry import trace\n"
    "tracer = trace.get_tracer('shop')\n"
    "\n"
    "with tracer.start_as_current_span('boot.module'):\n"
    "    pass\n"
    "\n\n"
    "class Orders:\n"
    "    def place(self, cart):\n"
    "        with tracer.start_as_current_span('orders.place'):\n"
    "            return cart\n"
    "\n"
    "    def ship(self, op):\n"
    "        with tracer.start_as_current_span(f'orders.{op}'):\n"
    "            return op\n"
    "\n"
    "    def replace(self, cart):\n"
    "        with tracer.start_as_current_span('orders.place'):\n"
    "            return cart\n"
    "\n\n"
    "@tracer.start_as_current_span('audit.decorated')\n" + "@other\n" * OTHER_DECORATORS + "def audit(x):\n"
    "    return x\n"
    "\n\n"
    "@tracer.start_as_current_span('audit.too_far')\n" + "@other\n" * (OTHER_DECORATORS + 1) + "def too_far(x):\n"
    "    return x\n"
)
BILLING = (
    "from opentelemetry import trace\n"
    "tracer = trace.get_tracer('billing')\n"
    "\n\n"
    "def charge(cart):\n"
    "    with tracer.start_as_current_span('orders.place'):\n"
    "        pass\n"
    "    with tracer.start_as_current_span('Billing.Charge'):\n"
    "        return cart\n"
    "\n\n"
    "def pay(n):\n"
    + "".join(f"    with tracer.start_as_current_span('pay.{c * k}'):\n        pass\n" for k, c in enumerate("abcdef", 1))
    + "    return n\n"
)
FILES = {"shop/__init__.py": "", "shop/orders.py": ORDERS, "shop/billing.py": BILLING}


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> tuple[KuzuAdapter, dict[str, Path]]:
    repo = tmp_path_factory.mktemp("span") / "repo"
    graph = build_python_graph(repo, FILES)
    db = repo / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    adapter = KuzuAdapter(db)
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter, {"": repo}


def lookup(shop, name: str, **options) -> SpanResult:
    adapter, roots = shop
    return find_span(adapter, name, roots, with_impact=False, **options)


def owners(result: SpanResult) -> list[tuple[str, str]]:
    """(span name at the site, the symbol it belongs to) for each match, in reply order."""
    return [(m.site.name, m.symbol.qualified if m.symbol else "-") for m in result.matches]


# -- how a query matches -----------------------------------------------------------------------------------------


def test_an_exact_name_also_finds_the_dynamic_names_whose_pattern_it_fits_literal_sites_first(shop) -> None:
    result = lookup(shop, "orders.place")
    assert result.how == "exact + pattern"
    # Orders.replace's literal site comes after Orders.ship's dynamic one in the file, but before it in the reply.
    assert owners(result) == [
        ("orders.place", "charge"), ("orders.place", "Orders.place"), ("orders.place", "Orders.replace"),
        ("orders.*", "Orders.ship"),
    ]  # fmt: skip
    assert result.total_sites == 4


def test_a_name_only_a_dynamic_pattern_fits(shop) -> None:
    result = lookup(shop, "orders.cancel")
    assert (result.how, owners(result)) == ("pattern", [("orders.*", "Orders.ship")])


def test_a_glob_matches_names_and_case_is_tried_last(shop) -> None:
    assert (lookup(shop, "Billing.*").how, owners(lookup(shop, "Billing.*"))) == ("glob", [("Billing.Charge", "charge")])
    result = lookup(shop, "billing.charge")
    assert (result.how, owners(result)) == ("case-insensitive", [("Billing.Charge", "charge")])


def test_no_match_suggests_up_to_five_names_that_contain_the_query_nearest_length_first(shop) -> None:
    result = lookup(shop, "pay")
    assert (result.how, result.matches) == ("none", [])
    assert result.suggestions == ["pay.a", "pay.bb", "pay.ccc", "pay.dddd", "pay.eeeee"]


def test_an_empty_query_lists_every_name_most_sites_first(shop) -> None:
    result = lookup(shop, "")
    assert result.how == "list"
    assert result.listing[0] == ("orders.place", 3)
    assert result.listing[1:4] == [("Billing.Charge", 1), ("audit.decorated", 1), ("audit.too_far", 1)]  # then by name
    assert lookup(shop, " * ").listing == result.listing


def test_max_sites_caps_the_matches_but_not_the_count(shop) -> None:
    result = lookup(shop, "orders.place", max_sites=1)
    assert (len(result.matches), result.total_sites) == (1, 4)
    assert len(lookup(shop, "orders.place", max_sites=0).matches) == 1  # at least one


# -- which symbol a site belongs to ------------------------------------------------------------------------------


def test_a_site_belongs_to_the_innermost_definition_around_it_else_its_file(shop) -> None:
    assert owners(lookup(shop, "orders.place"))[1] == ("orders.place", "Orders.place")  # the method, not the class
    assert owners(lookup(shop, "boot.module")) == [("boot.module", "orders.py")]


def test_a_decorator_names_the_definition_up_to_twenty_lines_below_it(shop) -> None:
    assert owners(lookup(shop, "audit.decorated")) == [("audit.decorated", "audit")]
    assert owners(lookup(shop, "audit.too_far")) == [("audit.too_far", "orders.py")]  # 21 lines: its file


# -- the reply ---------------------------------------------------------------------------------------------------


def node(kind: str, name: str, line: int | None = 3) -> NodeInfo:
    return NodeInfo(
        id=f"shop/a.py:{name}:{kind}", name=name, kind=kind, file_path="shop/a.py", start_line=line, end_line=line, is_test=False
    )


def match(symbol: NodeInfo | None, *, name: str = "a.b", callers: int = 0, tests: tuple[str, ...] = ()) -> SpanMatch:
    shown = [node("Function", f"caller{i}") for i in range(min(callers, 3))]
    return SpanMatch(
        site=SpanSite(name=name, dynamic=False, file_path="shop/a.py", line=4, form="otel"),
        symbol=symbol,
        callers=shown,
        caller_count=callers,
        dependents=callers * 2,
        test_files=list(tests),
    )


@pytest.mark.parametrize(
    ("how", "note"),
    [
        ("exact", ""),
        ("pattern", " (matched a dynamic name pattern)"),
        ("exact + pattern", " (incl. dynamic patterns)"),
        ("glob", " (glob)"),
        ("case-insensitive", " (case-insensitive)"),
    ],
)
def test_a_reply_counts_the_sites_and_says_how_they_matched(how: str, note: str) -> None:
    one = SpanResult(query="a.b", how=how, total_sites=1, matches=[match(None)])
    assert format_span(one).splitlines()[:2] == ['# span: "a.b"', f"1 site emits it{note}; 0 ms."]
    two = SpanResult(query="a.b", how=how, total_sites=2, matches=[match(None), match(None)])
    assert format_span(two).splitlines()[1] == f"2 sites emit it{note}; 0 ms."
    assert "Next:" not in format_span(two)  # no symbol to run `impact` on


def test_a_definition_gets_its_callers_tests_and_id_a_file_gets_none_of_them() -> None:
    fn = match(node("Function", "place"), callers=5, tests=("tests/test_a.py",))
    text = format_span(SpanResult(query="a.b", how="exact", total_sites=2, matches=[fn, match(node("File", "a.py", None))]))
    assert "   callers 5: caller0 [shop/a.py:3], caller1 [shop/a.py:3], caller2 [shop/a.py:3] +2 more; 10 dependents" in text
    assert "   tests that reach it: tests/test_a.py" in text
    assert text.count("   id: `") == 1
    assert text.endswith("\nNext: `impact` on an id above for the full blast radius; `trace` from an entry point to it.")
    lonely = format_span(SpanResult(query="a.b", how="exact", total_sites=1, matches=[match(node("Function", "f"))]))
    assert "no callers in the graph" in lonely and "tests that reach it: none found" in lonely


def test_a_reply_that_does_not_fit_says_how_much_it_left_out() -> None:
    many = SpanResult(query="a.b", how="exact", total_sites=40, matches=[match(node("Function", f"f{i}")) for i in range(40)])
    lines = format_span(many, token_budget=200).splitlines()
    # The note on what was cut, then the next step (the budget keeps room for both).
    assert lines[-3].startswith("…") and lines[-3].endswith(" more site(s) (raise max_sites or token_budget).")
    assert lines[-1].startswith("Next: ")
    listing = SpanResult(query="", how="list", listing=[(f"name{i}", 1) for i in range(300)])
    assert format_span(listing, token_budget=100).splitlines()[-1].endswith(" more names (pass a name or a glob like `orders.*`).")
