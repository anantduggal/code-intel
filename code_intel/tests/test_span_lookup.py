"""How ``span`` finds a span name and words its reply: the match tiers, which symbol a site belongs to, and the cuts.

The lookup tests share one fixture repo, built through the real pipeline into a graph. The reply tests format
``SpanResult`` values directly.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.spans import (
    How,
    SpanMatch,
    SpanResult,
    SpanSite,
    _decorated,
    _Def,
    _innermost,
    extract_spans,
    find_span,
    format_span,
)
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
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
    "        pass\n"
    "    with tracer.start_as_current_span('billing.charge'):\n"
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
    glob = lookup(shop, "Billing.*")
    assert (glob.how, owners(glob)) == ("glob", [("Billing.Charge", "charge")])  # case counts in a glob
    exact = lookup(shop, "billing.charge")
    assert (exact.how, owners(exact)) == ("exact", [("billing.charge", "charge")])  # not Billing.Charge as well
    any_case = lookup(shop, "BILLING.CHARGE")
    assert (any_case.how, owners(any_case)) == ("case-insensitive", [("Billing.Charge", "charge"), ("billing.charge", "charge")])


def test_a_glob_lists_each_site_once_dynamic_ones_included(shop) -> None:
    result = lookup(shop, "orders.*", max_sites=10)  # the glob also fits the f-string site's own pattern, orders.*
    assert (result.how, result.total_sites) == ("glob", 4)
    assert owners(result) == [
        ("orders.place", "charge"), ("orders.place", "Orders.place"), ("orders.place", "Orders.replace"),
        ("orders.*", "Orders.ship"),
    ]  # fmt: skip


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


LIB = "def solo(x): return tracer.start_span('lib.solo')\n\n\ndef run(x):\n    with tracer.start_span('lib.run'):\n        return x\n"


def loaded(tmp_path: Path, files: dict[str, str], *, end_lines: dict[str, int | None]) -> tuple[KuzuAdapter, dict[str, Path]]:
    """A fixture repo in a graph, with the end lines of the named nodes replaced first."""
    graph = build_python_graph(tmp_path / "repo", files)
    for node_id, end in end_lines.items():
        node = graph.get_node(node_id)
        assert node is not None
        node.end_line = end
    adapter = KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter, {"": tmp_path / "repo"}


def test_a_definition_the_graph_has_no_end_line_for_covers_only_its_first_line(tmp_path: Path) -> None:
    shop = loaded(tmp_path, {"lib.py": LIB}, end_lines={"lib.py:solo:Function": 0, "lib.py:run:Function": None})
    assert owners(lookup(shop, "lib.solo")) == [("lib.solo", "solo")]
    assert owners(lookup(shop, "lib.run")) == [("lib.run", "lib.py")]


def test_a_file_that_cannot_be_read_has_no_spans(tmp_path: Path) -> None:
    shop = loaded(tmp_path, {"lib.py": LIB, "other.py": LIB.replace("lib.", "other.")}, end_lines={})
    (tmp_path / "repo" / "lib.py").unlink()
    (tmp_path / "repo" / "lib.py").mkdir()  # still there, but reading it fails
    assert lookup(shop, "lib.run").how == "none"
    assert owners(lookup(shop, "other.run")) == [("other.run", "run")]


def test_one_name_on_one_line_is_one_site_whichever_forms_find_it() -> None:
    text = 'tracer.start_span(name="x")\nwithSpan("a")(withSpan("a"))\nwithSpan("a")\n'
    assert [(s.name, s.line) for s in extract_spans(text, "f.ts")] == [("x", 1), ("a", 2), ("a", 3)]


CALLED = "def target():\n    with tracer.start_span('lib.target'):\n        return 1\n\n\n" + "".join(
    f"def c_{n}():\n    return target()\n\n\n" for n in "eadbc"
)


def test_the_callers_shown_are_the_same_however_the_graph_was_stored(tmp_path: Path) -> None:
    """Five callers, equally certain, in one file: the reply shows the first three by line, whatever order the
    database returns them in (it returns storage order, which differs between builds of the same graph)."""
    shown = []
    for name, order in (("forward", list), ("backward", lambda items: list(reversed(items)))):
        built = build_python_graph(tmp_path / name / "repo", {"lib.py": CALLED})
        graph = KnowledgeGraph()
        for node in order(built.nodes()):
            graph.add_node(node)
        for edge in order(list(built.iter_edges())):
            graph.add_edge(edge)
        adapter = KuzuAdapter(tmp_path / name / "graph.db")
        adapter.init_db()
        adapter.bulk_load(graph)
        (match,) = find_span(adapter, "lib.target", {"": tmp_path / name / "repo"}).matches
        shown.append((match.caller_count, [caller.name for caller in match.callers]))
    assert shown == [(5, ["c_e", "c_a", "c_d"])] * 2


def test_ties_the_later_starting_definition_owns_a_site_and_a_decorator_decorates_the_shorter_callable() -> None:
    """Python source does not make these ties (definitions nest or are apart), but a graph can hold them."""
    site = SpanSite(name="a.b", dynamic=False, file_path="shop/a.py", line=5, form="otel")
    early, late = node("Function", "early"), node("Function", "late")
    assert _innermost(site, [_Def(early, 3, 6), _Def(late, 4, 7)]) is late
    assert _innermost(site, [_Def(late, 4, 7), _Def(early, 3, 6)]) is late
    lines = [""] * 4 + ["@tracer.start_as_current_span('a.b')"] + [""] * 10
    long, short = node("Function", "long"), node("Method", "short")
    assert _decorated(site, [_Def(long, 6, 12), _Def(short, 6, 8)], lines) is short
    assert _decorated(site, [_Def(short, 6, 8), _Def(long, 6, 12)], lines) is short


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
def test_a_reply_counts_the_sites_and_says_how_they_matched(how: How, note: str) -> None:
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


@pytest.mark.parametrize("token_budget", [120, 200, 450, 900])
def test_a_reply_that_does_not_fit_says_how_much_it_left_out(token_budget: int) -> None:
    many = SpanResult(query="a.b", how="exact", total_sites=40, matches=[match(node("Function", f"f{i}")) for i in range(40)])
    text = format_span(many, token_budget=token_budget)
    shown = sum(line.split(".", 1)[0].isdigit() for line in text.splitlines())
    assert 0 < shown < 40
    assert f"\n…{40 - shown} more site(s) (raise max_sites or token_budget)." in text
    listing = SpanResult(query="", how="list", listing=[(f"name{i}", 1) for i in range(300)])
    text = format_span(listing, token_budget=token_budget)
    shown = text.count("\n- `")
    assert 0 < shown < 300
    assert text.endswith(f"\n…{300 - shown} more names (pass a name or a glob like `orders.*`).")


def test_the_listing_gives_a_count_for_a_name_with_more_than_one_site() -> None:
    listing = SpanResult(query="", how="list", total_names=2, total_sites=4, files_scanned=9, listing=[("a.b", 3), ("c", 1)])
    assert format_span(listing).splitlines() == [
        "# span names: 2 names at 4 sites (9 files scanned, 0 ms)",
        "- `a.b` (3 sites)",
        "- `c`",
    ]
