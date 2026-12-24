"""overview: the shape of a folder, a file or a community, counted from a fixture shop's graph."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.advanced.budget import estimate_tokens
from code_intel.advanced.mcp import register_advanced_tools
from code_intel.advanced.overview import Place, format_overview, overview
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import build_python_graph

SHOP = {
    "shop/__init__.py": "",
    "shop/core/__init__.py": "",
    "shop/core/money.py": (
        "import decimal\n\n\n"
        "def round_money(x):\n    return decimal.Decimal(x).quantize(decimal.Decimal('0.01'))\n\n\n"
        "def apply_discount(total, code):\n"
        "    if code == 'SAVE10':\n        return round_money(total * 0.9)\n    return round_money(total)\n"
    ),
    "shop/core/cart.py": (
        "from shop.core.money import apply_discount, round_money\n\n\n"
        "class Cart:\n    def __init__(self):\n        self.items = []\n\n"
        "    def total(self):\n        return round_money(sum(self.items))\n\n\n"
        "def cart_total(cart, code=None):\n    return apply_discount(cart.total(), code)\n"
    ),
    "shop/web/__init__.py": "",
    "shop/web/api.py": (
        "import json\n\nfrom shop.core.cart import Cart, cart_total\n\n\n"
        "def create_order(request):\n    cart = Cart()\n    return json.dumps(str(cart_total(cart, request)))\n"
    ),
    "shop/web/views.py": (
        "from shop.core.cart import cart_total\n\n\n"
        "def show_cart(cart):\n    return render(cart_total(cart))\n\n\n"
        "def render(value):\n    return str(value)\n"
    ),
    "shop/jobs.py": ("from shop.core.money import round_money\n\n\ndef nightly():\n    return round_money(1) + round_money(2)\n"),
    "tests/test_cart.py": (
        "from shop.core.cart import Cart, cart_total\nfrom shop.core.money import round_money\n\n\n"
        "def test_total():\n    assert cart_total(Cart()) == 0\n\n\n"
        "def test_round():\n    assert round_money(1) == 1\n\n\n"
        "def test_round_again():\n    assert round_money(2) == 2\n"
    ),
}

ROUND = "shop/core/money.py:round_money:Function"
CART_TOTAL = "shop/core/cart.py:cart_total:Function"
CREATE_ORDER = "shop/web/api.py:create_order:Function"
CHECKOUT_FLOW = "community:7:Community"


@pytest.fixture(scope="module")
def shop_db(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("overview")
    graph = build_python_graph(root / "repo", SHOP)
    # Two communities share a name, as communities named after their folders do; the larger is meant by the name.
    for cid, members in ((CHECKOUT_FLOW, (CREATE_ORDER, CART_TOTAL, ROUND)), ("community:8:Community", (ROUND,))):
        graph.add_node(Node(id=cid, name="checkout flow", kind=NodeKind.COMMUNITY, file_path="", metadata={"member_count": len(members)}))
        for member in members:
            graph.add_edge(Edge(member, cid, EdgeType.MEMBER_OF))
    db = root / "repo" / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    adapter = KuzuAdapter(db)
    adapter.init_db()
    adapter.bulk_load(graph)
    del adapter
    return db


@pytest.fixture(scope="module")
def adapter(shop_db) -> KuzuAdapter:
    a = KuzuAdapter(shop_db)
    a.init_db(read_only=True)
    return a


def _names(ranked) -> list[str]:
    return [r.node.qualified for r in ranked]


def test_entry_points_are_what_code_outside_uses_ranked_by_how_many_files_use_it(adapter):
    r = overview(adapter, "shop/core")
    assert _names(r.entry_points)[:3] == ["cart_total", "round_money", "Cart"]
    assert r.entry_points[0].why == "used from 2 files outside"


def test_a_symbol_with_no_caller_is_an_entry_point_ranked_by_what_it_calls(adapter):
    r = overview(adapter, "shop/web")
    assert _names(r.entry_points) == ["create_order", "show_cart"]
    assert r.entry_points[0].why == "no caller in the graph; calls 2"


def test_tests_that_use_an_area_are_counted_apart_from_the_code_that_uses_it(adapter):
    r = overview(adapter, "shop/core")
    assert [p.name for p in r.used_by] == ["shop/web", "shop"]
    assert r.tested_by == Place("tests", 7, 1)


def test_a_test_calling_a_symbol_does_not_make_it_most_called(adapter):
    # round_money: called by apply_discount, Cart.total and nightly, and by two tests that do not count.
    r = overview(adapter, "")
    assert [(x.node.qualified, x.why) for x in r.most_called] == [("round_money", "3 callers"), ("cart_total", "2 callers")]


def test_test_code_is_listed_when_the_area_is_all_tests(adapter):
    assert _names(overview(adapter, "tests").entry_points) == ["test_total", "test_round", "test_round_again"]


def test_what_an_area_depends_on_is_counted_by_folder_and_packages_by_file(adapter):
    r = overview(adapter, "shop/web")
    assert [(p.name, p.files) for p in r.depends_on] == [("shop/core", 2)]
    assert [(p.name, p.files) for p in r.external] == [("json", 1)]


def test_the_layout_counts_symbols_per_top_folder_or_file(adapter):
    assert [(p.name, p.uses, p.files) for p in overview(adapter, "").layout] == [("shop/", 10, 5), ("tests/", 3, 1)]
    assert [p.name for p in overview(adapter, "shop/core").layout] == ["cart.py", "money.py"]


def test_a_file_is_found_by_the_end_of_its_path_and_its_neighbours_are_files(adapter):
    r = overview(adapter, "core/cart.py")
    assert r.scope is not None and (r.scope.label, r.scope.note) == ("shop/core/cart.py", "read as shop/core/cart.py")
    assert [p.name for p in r.depends_on] == ["shop/core/money.py"]
    assert [p.name for p in r.used_by] == ["shop/web/api.py", "shop/web/views.py"]


def test_a_community_is_found_by_its_id_or_by_name_the_largest_of_that_name(adapter):
    by_id = overview(adapter, "community:7")
    by_name = overview(adapter, "Checkout Flow")
    assert by_id.scope is not None and by_name.scope is not None
    assert by_id.scope.label == by_name.scope.label == f"community 'checkout flow' ({CHECKOUT_FLOW})"
    assert (by_id.scope.note, by_name.scope.note) == ("", "the largest of 2 communities named 'checkout flow'")
    assert sorted(by_name.kinds.items()) == [("Function", 3)]
    assert [p.name for p in by_name.layout] == ["shop/core", "shop/web"]


def test_the_communities_an_area_spans_are_listed(adapter):
    assert [(p.name, p.uses) for p in overview(adapter, "shop/core").communities] == [("checkout flow", 3)]


def test_an_unknown_target_is_an_error_with_the_nearest_paths(adapter):
    r = overview(adapter, "carts")
    assert r.error == "no single folder, file or community matches 'carts'"
    assert r.suggestions == ["shop/core/cart.py"]
    assert format_overview(r) == "overview: no single folder, file or community matches 'carts'\nDid you mean: shop/core/cart.py"


def test_a_path_ending_that_several_files_share_lists_them_instead_of_picking_one(adapter):
    r = overview(adapter, "__init__.py")
    assert r.scope is None
    assert r.suggestions == ["shop/__init__.py", "shop/web/__init__.py", "shop/core/__init__.py"]


def test_the_answer_keeps_whole_sections_within_the_budget_and_names_what_it_cut(adapter):
    r = overview(adapter, "shop/core")
    r.used_by = [Place(f"shop/area{i}", 1, 1) for i in range(200)]  # one section far too long to fit
    cut = format_overview(r, token_budget=300)
    assert estimate_tokens(cut) <= 300
    assert cut.startswith("Overview of shop/core/: 3 files, 6 symbols (3 functions, 2 methods, 1 class)\n")
    assert "Used by" not in cut and "\nExternal: decimal (1)\n" in cut  # a later section that fits is kept
    assert cut.endswith("\n(cut to fit 300 tokens: used by; --json or a larger budget gives all)")


def test_json_holds_every_section(adapter):
    data = json.loads(json.dumps(overview(adapter, "shop/core").as_dict()))
    assert data["scope"] == {"kind": "folder", "label": "shop/core/"}
    assert data["entry_points"][0]["id"] == CART_TOTAL and data["tested_by"] == {"name": "tests", "uses": 7, "files": 1}


def test_the_cli_and_the_mcp_tool_give_the_answer_the_function_gives(adapter, shop_db, tmp_path):
    from code_intel.advanced.cli import overview_cmd

    db = shutil.copytree(shop_db.parent, tmp_path / "by-hand") / shop_db.name  # in the project's folder it would be built again

    text = format_overview(overview(adapter, "shop/core"))
    cli = CliRunner().invoke(overview_cmd, ["shop/core", "--db", str(db)])
    assert (cli.exit_code, cli.output) == (0, text + "\n")
    assert CliRunner().invoke(overview_cmd, ["carts", "--db", str(db)]).exit_code == 2

    tools = {}

    class _Server:
        def add_tool(self, fn, name):
            tools[name] = fn

    assert register_advanced_tools(_Server(), adapter, enabled=["overview"]) == ["overview"]
    assert asyncio.run(tools["overview"]("shop/core")) == text
