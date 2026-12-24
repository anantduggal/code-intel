"""trace: the call paths between two symbols, shortest first, with path:line per hop (MCP tool + CLI)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.advanced import ADVANCED_TOOLS
from code_intel.advanced.budget import estimate_tokens
from code_intel.advanced.mcp import enabled_advanced_tools, register_advanced_tools
from code_intel.advanced.resolve import resolve
from code_intel.advanced.trace import format_trace, trace
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import build_python_graph

SHOP = {
    "shop/__init__.py": "",
    "shop/money.py": (
        "def round_money(x):\n"
        "    return round(x, 2)\n"
        "\n\n"
        "def apply_discount(total, code):\n"
        "    if code == 'SAVE10':\n"
        "        return round_money(total * 0.9)\n"
        "    return round_money(total)\n"
    ),
    "shop/cart.py": (
        "from shop.money import apply_discount, round_money\n"
        "\n\n"
        "class Cart:\n"
        "    def __init__(self):\n"
        "        self.items = []\n"
        "        self.created = stamp()\n"
        "\n"
        "    def total(self):\n"
        "        return round_money(sum(self.items))\n"
        "\n\n"
        "def stamp():\n"
        "    return 0\n"
        "\n\n"
        "def cart_total(cart: Cart, code=None):\n"
        "    subtotal = cart.total()\n"
        "    return apply_discount(subtotal, code)\n"
    ),
    "shop/orders.py": (
        "class OrderService:\n"
        "    def place(self, cart, customer_id, total):\n"
        "        return {'customer': customer_id, 'total': total}\n"
    ),
    "shop/checkout.py": (
        "from shop.cart import Cart, cart_total\n"
        "from shop.orders import OrderService\n"
        "\n\n"
        "def checkout(cart, customer_id, code=None):\n"
        "    total = cart_total(cart, code)\n"
        "    service = OrderService()\n"
        "    return service.place(cart, customer_id, total)\n"
        "\n\n"
        "def new_cart():\n"
        "    return Cart()\n"
    ),
    "shop/api.py": (
        "from shop.checkout import checkout\n"
        "\n\n"
        "def create_order(request):\n"
        "    return checkout(request.cart, request.user)\n"
    ),
    "shop/legacy.py": "def checkout(order):\n    return order\n",
    "shop/jobs.py": (
        "from shop.cart import stamp\n"
        "\n\n"
        "class Job:\n"
        "    def run(self):\n"
        "        return self.step()\n"
        "\n"
        "    def step(self):\n"
        "        raise NotImplementedError\n"
        "\n\n"
        "class StampJob(Job):\n"
        "    def step(self):\n"
        "        return stamp()\n"
    ),
    "tests/test_checkout.py": (
        "from shop.checkout import checkout, new_cart\n"
        "\n\n"
        "def test_checkout():\n"
        "    assert checkout(new_cart(), 'c1')\n"
    ),
}

CREATE_ORDER = "shop/api.py:create_order:Function"
CHECKOUT = "shop/checkout.py:checkout:Function"
CART_TOTAL = "shop/cart.py:cart_total:Function"
APPLY = "shop/money.py:apply_discount:Function"
ROUND = "shop/money.py:round_money:Function"
TOTAL = "shop/cart.py:Cart.total:Method"


@pytest.fixture(scope="module")
def shop_db(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("trace")
    graph = build_python_graph(root / "repo", SHOP)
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


def _ids(path) -> list[str]:
    return [h.node.id for h in path.hops]


# -- resolution --------------------------------------------------------------------------------------------------


def test_resolves_ids_names_paths_and_qualified_names(adapter) -> None:
    assert resolve(adapter, CREATE_ORDER).best.id == CREATE_ORDER
    assert resolve(adapter, "create_order").best.id == CREATE_ORDER
    assert resolve(adapter, "shop/checkout.py:checkout").best.id == CHECKOUT
    assert resolve(adapter, "Cart.total").best.id == TOTAL
    assert resolve(adapter, "shop/money.py").best.kind == "File"
    assert resolve(adapter, "CREATE_ORDER").best.id == CREATE_ORDER  # case-insensitive fallback
    assert not resolve(adapter, "no_such_symbol").found
    ambiguous = resolve(adapter, "checkout")
    assert ambiguous.ambiguous and {c.id for c in ambiguous.candidates} >= {CHECKOUT, "shop/legacy.py:checkout:Function"}


# -- paths -------------------------------------------------------------------------------------------------------


def test_finds_the_call_path_with_lines_per_hop(adapter) -> None:
    result = trace(adapter, "create_order", "apply_discount")
    assert result.paths, format_trace(result)
    path = result.paths[0]
    assert _ids(path) == [CREATE_ORDER, CHECKOUT, CART_TOTAL, APPLY]
    assert [h.call_line for h in path.hops[1:]] == [5, 6, 19]  # the call sites, in the caller's file
    assert path.hops[0].node.start_line == 4 and path.hops[-1].node.file_path == "shop/money.py"


def test_lists_shortest_first_then_by_confidence(adapter) -> None:
    result = trace(adapter, "create_order", "round_money")
    assert len(result.paths) == 2
    assert [p.length for p in result.paths] == [4, 4]
    assert _ids(result.paths[0])[3] == APPLY  # confidence 1.0 before the 0.8 receiver-typed call to Cart.total
    assert _ids(result.paths[1])[3] == TOTAL
    assert result.paths[0].confidence > result.paths[1].confidence


def test_more_hops_than_allowed_is_no_path(adapter) -> None:
    assert not trace(adapter, "create_order", "round_money", max_hops=3).paths


def test_goes_through_a_constructor(adapter) -> None:
    result = trace(adapter, "new_cart", "stamp")
    assert result.paths, format_trace(result)
    path = result.paths[0]
    assert _ids(path) == ["shop/checkout.py:new_cart:Function", "shop/cart.py:Cart:Class",
                          "shop/cart.py:Cart.__init__:Method", "shop/cart.py:stamp:Function"]
    assert "constructor" in format_trace(result)


def test_a_class_that_an_attribute_holds_is_no_override(tmp_path) -> None:
    source = (
        "class Box:\n    pass\n\n\nclass Maker:\n    box_class = Box\n\n    def make(self):\n        return self.box_class()\n"
    )
    db = KuzuAdapter(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(build_python_graph(tmp_path / "repo", {"boxes.py": source}))
    text = format_trace(trace(db, "make", "Box"))
    assert "called at boxes.py:9 (uncertain), may build this class" in text
    assert "override" not in text


def test_a_class_target_is_reached_through_its_methods(adapter) -> None:
    result = trace(adapter, "checkout", "OrderService")
    ends = {_ids(p)[-1] for p in result.paths}
    assert {"shop/orders.py:OrderService:Class", "shop/orders.py:OrderService.place:Method"} <= ends


def test_no_path_reports_the_reverse_direction(adapter) -> None:
    result = trace(adapter, "round_money", "create_order")
    assert not result.paths
    assert result.reverse is not None and _ids(result.reverse)[0] == CREATE_ORDER
    text = format_trace(result)
    assert "No CALLS path" in text and "The other way" in text


def test_unknown_symbol_and_same_symbol_are_explained(adapter) -> None:
    assert "No symbol matches source `nope`" in format_trace(trace(adapter, "nope", "checkout"))
    assert "same symbol" in format_trace(trace(adapter, CHECKOUT, CHECKOUT))
    assert "unknown edge type" in format_trace(trace(adapter, "checkout", "stamp", edge_types=["BOGUS"]))


def test_follows_overrides_in_subclasses(adapter) -> None:
    result = trace(adapter, "Job.run", "stamp")
    assert result.paths, format_trace(result)
    # The graph's own override_dispatch edge (self.step() may run StampJob.step) is the shortest path ...
    assert _ids(result.paths[0]) == ["shop/jobs.py:Job.run:Method", "shop/jobs.py:StampJob.step:Method",
                                     "shop/cart.py:stamp:Function"]
    assert result.paths[0].hops[1].via == "dispatch"
    assert "may dispatch to this override" in format_trace(result)
    # ... and the trace's own override hop from the base method is still listed.
    by_ids = {tuple(_ids(p)): p for p in result.paths}
    via_base = by_ids[("shop/jobs.py:Job.run:Method", "shop/jobs.py:Job.step:Method",
                       "shop/jobs.py:StampJob.step:Method", "shop/cart.py:stamp:Function")]
    assert via_base.hops[2].via == "override"
    assert "override of Job.step" in format_trace(result)



def test_goes_through_a_nested_def_to_what_it_calls(tmp_path) -> None:
    graph = build_python_graph(tmp_path / "repo", {
        "shop/__init__.py": "",
        "shop/receipts.py": "def format_receipt(order):\n    return str(order)\n",
        "shop/tools.py": (
            "from shop.receipts import format_receipt\n\n\n"
            "def register_tools(app):\n"
            "    @app.tool()\n"
            "    def receipt_tool(order):\n"
            "        return format_receipt(order)\n"
            "    return receipt_tool\n"
        ),
    })
    db = KuzuAdapter(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    result = trace(db, "register_tools", "format_receipt")
    assert result.paths, format_trace(result)
    assert _ids(result.paths[0]) == ["shop/tools.py:register_tools:Function",
                                     "shop/tools.py:register_tools.receipt_tool:Function",
                                     "shop/receipts.py:format_receipt:Function"]
    assert "nested def in register_tools" in format_trace(result)


def test_goes_through_a_class_defined_in_a_def_to_what_it_calls(tmp_path) -> None:
    graph = build_python_graph(tmp_path / "repo", {
        "shop/__init__.py": "",
        "shop/receipts.py": "def format_receipt(order):\n    return str(order)\n",
        "shop/tools.py": (
            "from shop.receipts import format_receipt\n\n\n"
            "def register_tools(app):\n"
            "    class ReceiptTool:\n"
            "        def __init__(self, order):\n"
            "            self.text = format_receipt(order)\n\n"
            "    app.add(ReceiptTool)\n"
        ),
    })
    db = KuzuAdapter(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    result = trace(db, "register_tools", "format_receipt")
    assert result.paths, format_trace(result)
    assert _ids(result.paths[0]) == ["shop/tools.py:register_tools:Function",
                                     "shop/tools.py:register_tools.ReceiptTool:Class",
                                     "shop/tools.py:register_tools.ReceiptTool.__init__:Method",
                                     "shop/receipts.py:format_receipt:Function"]

def test_near_misses_resolve_or_suggest(adapter) -> None:
    near = resolve(adapter, "BaseJob.run")  # no such class, but one method named run
    assert near.best.id == "shop/jobs.py:Job.run:Method" and near.how.startswith("nearest")
    assert "not found; using `Job.run`" in format_trace(trace(adapter, "BaseJob.run", "stamp"))
    text = format_trace(trace(adapter, "apply_disc", "stamp"))
    assert "Did you mean: `shop/money.py:apply_discount:Function`" in text
    assert not resolve(adapter, "Widget.step").found  # two methods named step: suggest, never guess
    assert len(resolve(adapter, "Widget.step").suggestions) == 2


def test_ambiguous_names_say_so_and_still_trace(adapter) -> None:
    result = trace(adapter, "checkout", "apply_discount")
    assert _ids(result.paths[0]) == [CHECKOUT, CART_TOTAL, APPLY]
    assert "matched 2 symbols" in format_trace(result)


def test_output_is_token_budgeted_and_cuts_whole_paths(tmp_path) -> None:
    fan = "def sink():\n    return 1\n\n\n" + "".join(f"def step_{i}():\n    return sink()\n\n\n" for i in range(30))
    fan += "def hub():\n" + "".join(f"    step_{i}()\n" for i in range(30))
    graph = build_python_graph(tmp_path / "repo", {"shop/fan.py": fan})
    adapter = KuzuAdapter(tmp_path / "fan.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    result = trace(adapter, "hub", "sink", max_paths=30)
    assert len(result.paths) == 30
    full = format_trace(result, token_budget=100_000)
    assert full.count("\n  → sink") == 30
    small = format_trace(result, token_budget=300)
    assert estimate_tokens(small) <= 300
    assert "more path(s) cut" in small
    assert small.count("\n  → sink") == small.count("\n  → step_")  # whole paths only
    assert estimate_tokens(format_trace(result)) <= 1500  # the default budget


# -- MCP + CLI ---------------------------------------------------------------------------------------------------


def test_tools_are_opt_in(tmp_path) -> None:
    assert enabled_advanced_tools(tmp_path, env={}) == []
    assert enabled_advanced_tools(tmp_path, env={"CODE_INTEL_TOOLS": "core"}) == []
    assert enabled_advanced_tools(tmp_path, env={"CODE_INTEL_TOOLS": "core,trace"}) == ["trace"]
    assert enabled_advanced_tools(tmp_path, env={"CODE_INTEL_TOOLS": "advanced"}) == list(ADVANCED_TOOLS)
    assert enabled_advanced_tools(tmp_path, env={"CODE_INTEL_TOOLS": "all"}) == list(ADVANCED_TOOLS)
    (tmp_path / ".code-intel.toml").write_text('[mcp]\ntools = ["trace"]\n')
    assert enabled_advanced_tools(tmp_path, env={}) == ["trace"]
    (tmp_path / ".code-intel.toml").write_text("[mcp\nbroken")
    assert enabled_advanced_tools(tmp_path, env={}) == []  # unreadable config: a warning, not a crash


def test_default_server_does_not_list_trace(shop_db, monkeypatch) -> None:
    from code_intel.explorer.app import create_mcp_server

    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    names = {t.name for t in asyncio.run(create_mcp_server(shop_db).list_tools())}
    assert "trace" not in names
    monkeypatch.setenv("CODE_INTEL_TOOLS", "core,trace")
    names = {t.name for t in asyncio.run(create_mcp_server(shop_db).list_tools())}
    assert "trace" in names


def test_mcp_tool_answers(adapter) -> None:
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP(name="t")
    assert register_advanced_tools(mcp, adapter, enabled=["trace"]) == ["trace"]
    tool = {t.name: t for t in asyncio.run(mcp.list_tools())}["trace"]
    assert tool.description.startswith("How does A reach B?")
    out = asyncio.run(mcp.call_tool("trace", {"source": "create_order", "target": "apply_discount"}))
    text = "".join(getattr(c, "text", "") for c in (out[0] if isinstance(out, tuple) else out))
    assert "1 path, shortest 3 hops" in text
    assert "→ apply_discount" in text and "called at shop/cart.py:19" in text


def test_cli_trace_text_and_json(shop_db) -> None:
    from code_intel.cli import cli

    runner = CliRunner()
    out = runner.invoke(cli, ["trace", "create_order", "apply_discount", "--db", str(shop_db)])
    assert out.exit_code == 0, out.output
    assert "create_order" in out.output and "→ checkout" in out.output
    out = runner.invoke(cli, ["trace", "create_order", "apply_discount", "--db", str(shop_db), "--json"])
    data = json.loads(out.output)
    assert [s["id"] for s in data["paths"][0]["steps"]] == [CREATE_ORDER, CHECKOUT, CART_TOTAL, APPLY]
    assert runner.invoke(cli, ["trace", "nope", "checkout", "--db", str(shop_db)]).exit_code == 2


def test_mcp_section_is_a_known_config_section(tmp_path) -> None:
    from code_intel.repo_config import parse_config

    cfg = parse_config({"mcp": {"tools": ["trace"]}}, tmp_path, tmp_path)
    assert cfg.warnings == ()
    assert list(cfg.section("mcp")["tools"]) == ["trace"]


def _function(graph: KnowledgeGraph, name: str) -> str:
    graph.add_node(Node(f"wide.py:{name}:Function", name, NodeKind.FUNCTION, "wide.py", start_line=1))
    return f"wide.py:{name}:Function"


def test_a_path_through_the_last_of_thousands_is_found(tmp_path: Path) -> None:
    """Both ends are hubs with 5,001 neighbours each, and one call joins the last of either side."""
    graph = KnowledgeGraph()
    start, goal = _function(graph, "start"), _function(graph, "goal")
    near, far = ([_function(graph, f"{side}{n:04d}") for n in range(5001)] for side in ("near", "far"))
    links = [*((start, n) for n in near), *((f, goal) for f in far), (near[-1], far[-1])]
    for source, target in links:
        graph.add_edge(Edge(source, target, EdgeType.CALLS, 1.0))
    adapter = KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    result = trace(adapter, "start", "goal")
    assert [[hop.node.name for hop in path.hops] for path in result.paths] == [["start", "near5000", "far5000", "goal"]]
    assert not result.truncated


def _layers(confidences: dict[int, float], tmp_path: Path) -> KuzuAdapter:
    """``start`` calls 12 functions, each of them the next 12, five layers deep, and the last ones call ``goal``: 248,832
    shortest paths. ``confidences``: of the links into the n-th function of a layer."""
    graph = KnowledgeGraph()
    layer = [_function(graph, "start")]
    for depth in range(5):
        further = [_function(graph, f"f{depth}_{n:02d}") for n in range(12)]
        for source in layer:
            for n, target in enumerate(further):
                graph.add_edge(Edge(source, target, EdgeType.CALLS, confidences.get(n, 0.8)))
        layer = further
    goal = _function(graph, "goal")
    for source in layer:
        graph.add_edge(Edge(source, goal, EdgeType.CALLS, 0.9))
    adapter = KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter


@pytest.mark.parametrize("confidences", [{}, {7: 1.0}, {n: 0.5 + n / 24 for n in range(12)}], ids=["equal", "one is sure", "mixed"])
def test_the_best_of_very_many_paths_is_found_both_ways(tmp_path: Path, confidences: dict[int, float]) -> None:
    adapter = _layers(confidences, tmp_path)
    best = max(range(12), key=lambda n: confidences.get(n, 0.8))
    result = trace(adapter, "start", "goal", max_paths=1)
    assert [hop.node.name for hop in result.paths[0].hops] == ["start", *(f"f{d}_{best:02d}" for d in range(5)), "goal"]
    other_way = trace(adapter, "goal", "start")
    assert not other_way.paths and other_way.reverse is not None and other_way.reverse.length == 6
    assert "No path the other way" not in format_trace(other_way)


def test_a_listing_that_stops_says_so(adapter: KuzuAdapter, monkeypatch: pytest.MonkeyPatch) -> None:
    whole = trace(adapter, "checkout", "round_money")
    monkeypatch.setattr("code_intel.advanced.trace._MAX_EXPANSIONS", whole.paths[0].length + 1)
    result = trace(adapter, "checkout", "round_money")
    assert result.paths[0].hops == whole.paths[0].hops
    assert result.truncated and "The listing stopped after" in format_trace(result)
