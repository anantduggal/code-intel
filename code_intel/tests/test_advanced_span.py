"""span: a trace span name -> the symbol that emits it, its callers and the tests that reach it (MCP tool + CLI)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.advanced.budget import estimate_tokens
from code_intel.advanced.mcp import enabled_advanced_tools, register_advanced_tools
from code_intel.advanced.spans import _INDEXES, extract_spans, find_span, format_span
from code_intel.db import KuzuAdapter
from code_intel.tests.graph_fixture import build_python_graph

ORDERS = (
    "from opentelemetry import trace\n"
    "\n"
    "tracer = trace.get_tracer('shop')\n"
    "\n\n"
    "class OrderService:\n"
    "    @tracer.start_as_current_span('orders.place')\n"
    "    def place(self, cart):\n"
    "        with tracer.start_as_current_span('orders.validate'):\n"
    "            validate(cart)\n"
    "        return {'items': cart}\n"
    "\n"
    "    def ship(self, order, carrier):\n"
    "        with tracer.start_as_current_span(f'orders.ship.{carrier}'):\n"
    "            return order\n"
    "\n\n"
    "def validate(cart):\n"
    "    return bool(cart)\n"
    "\n\n"
    "def checkout(cart):\n"
    "    service = OrderService()\n"
    "    return service.place(cart)\n"
)
SHOP = {
    "shop/__init__.py": "",
    "shop/orders.py": ORDERS,
    "tests/test_orders.py": (
        "from shop.orders import checkout\n"
        "\n\n"
        "def test_checkout():\n"
        "    assert checkout([1])\n"
    ),
}
PLACE = "shop/orders.py:OrderService.place:Method"
SHIP = "shop/orders.py:OrderService.ship:Method"


@pytest.fixture()
def shop(tmp_path) -> tuple[KuzuAdapter, Path, Path]:
    repo = tmp_path / "repo"
    graph = build_python_graph(repo, SHOP)
    db = repo / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    adapter = KuzuAdapter(db)
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter, repo, db


def test_extracts_otel_effect_tracer_logfire_and_go_forms() -> None:
    py = (
        "@tracer.start_as_current_span('a.decorated')\n"
        "def f():\n"
        "    with tracer.start_as_current_span(\"a.with\"):\n"
        "        s = tracer.start_span(name='a.kw')\n"
        "    with sentry_sdk.start_span(op='db', name='a.sentry'):\n"
        "        pass\n"
        "    with tracer.start_as_current_span(f'a.{kind}.x'):\n"
        "        pass\n"
        "@ddtracer.wrap('a.wrap')\n"
        "def g(): ...\n"
        "with logfire.span('a.logfire'):\n"
        "    pass\n"
        "name = compute_span(x)  # not a span literal\n"
    )
    got = {(s.name, s.line, s.form, s.dynamic) for s in extract_spans(py, "shop/a.py")}
    assert got == {
        ("a.decorated", 1, "otel", False), ("a.with", 3, "otel", False), ("a.kw", 4, "otel", False),
        ("a.sentry", 5, "otel", False), ("a.*.x", 7, "otel", True), ("a.wrap", 9, "tracer", False),
        ("a.logfire", 11, "logfire", False),
    }
    ts = (
        "export const getById = Effect.fn(\"Repo.getById\")(function* (id: string) {})\n"
        "const program = run.pipe(Effect.withSpan('main'))\n"
        "tracer.startActiveSpan(`cart.${op}`, (span) => {})\n"
        "const s = tracer.startSpan('cart.total')\n"
    )
    sites = extract_spans(ts, "web/repo.ts")
    assert [(s.name, s.line, s.dynamic) for s in sites] == [
        ("Repo.getById", 1, False), ("main", 2, False), ("cart.*", 3, True), ("cart.total", 4, False)]
    assert sites[0].binding == "getById" and sites[1].binding is None
    go = 'ctx, span := tracer.Start(ctx, "orders.Place")\n'
    assert [s.name for s in extract_spans(go, "svc/orders.go")] == ["orders.Place"]
    assert extract_spans(go, "svc/orders.py") == []  # the Go form only in Go files
    assert extract_spans("def plain():\n    return 1\n", "shop/x.py") == []


def test_span_maps_to_the_decorated_method_with_callers_and_tests(shop) -> None:
    adapter, repo, _ = shop
    result = find_span(adapter, "orders.place", {"": repo})
    assert len(result.matches) == 1
    m = result.matches[0]
    assert m.symbol.id == PLACE  # the decorator names the method below it, not the class around it
    assert m.site.line == 7
    assert "shop/orders.py:checkout:Function" in {c.id for c in m.callers}
    assert "tests/test_orders.py" in m.test_files


def test_span_inside_a_body_maps_to_the_enclosing_method(shop) -> None:
    adapter, repo, _ = shop
    assert find_span(adapter, "orders.validate", {"": repo}).matches[0].symbol.id == PLACE


def test_a_concrete_name_matches_a_dynamic_span(shop) -> None:
    adapter, repo, _ = shop
    result = find_span(adapter, "orders.ship.ups", {"": repo})
    assert result.how == "pattern" and result.matches[0].symbol.id == SHIP
    assert "dynamic name" in format_span(result)


def test_list_glob_and_near_misses(shop) -> None:
    adapter, repo, _ = shop
    listing = find_span(adapter, "", {"": repo})
    assert {n for n, _ in listing.listing} == {"orders.place", "orders.validate", "orders.ship.*"}
    assert len(find_span(adapter, "orders.*", {"": repo}).matches) == 3
    miss = find_span(adapter, "orders.plac", {"": repo})
    assert not miss.matches and "orders.place" in miss.suggestions
    assert "Close: `orders.place`" in format_span(miss)


def test_index_follows_the_working_tree_without_a_rebuild(shop) -> None:
    adapter, repo, _ = shop
    roots = {"": repo}
    assert not find_span(adapter, "orders.refund", roots).matches
    path = repo / "shop" / "orders.py"
    path.write_text(ORDERS + "\n\ndef refund(order):\n    with tracer.start_as_current_span('orders.refund'):\n"
                    "        return order\n")
    os.utime(path, ns=(time.time_ns(), time.time_ns() + 1_000_000_000))
    hit = find_span(adapter, "orders.refund", roots)
    assert hit.matches and hit.matches[0].site.line == 28  # 24 lines, 2 blank, def, with
    # The new function is not in the graph yet, so the site belongs to the file until the next build.
    assert hit.matches[0].symbol.kind == "File"


def test_output_is_token_budgeted(tmp_path) -> None:
    body = "".join(
        f"def step_{i}():\n    with tracer.start_as_current_span('jobs.step'):\n        return {i}\n\n\n"
        for i in range(60)
    )
    repo = tmp_path / "repo"
    graph = build_python_graph(repo, {"shop/jobs.py": body})
    adapter = KuzuAdapter(tmp_path / "jobs.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    result = find_span(adapter, "jobs.step", {"": repo}, max_sites=60)
    assert result.total_sites == 60
    text = format_span(result)
    assert estimate_tokens(text) <= 1500 and "more site(s)" in text
    small = format_span(result, token_budget=300)
    assert estimate_tokens(small) <= 300


def test_span_is_opt_in_and_served_on_request(shop, monkeypatch) -> None:
    from code_intel.explorer.app import create_mcp_server

    adapter, repo, db = shop
    assert "span" not in enabled_advanced_tools(repo, env={})
    assert "span" in enabled_advanced_tools(repo, env={"CODE_INTEL_TOOLS": "advanced"})  # the group grows
    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    assert "span" not in {t.name for t in asyncio.run(create_mcp_server(db).list_tools())}

    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP(name="t")
    register_advanced_tools(mcp, adapter, repo_path=str(repo), enabled=["span"], db_path=db)
    tool = {t.name: t for t in asyncio.run(mcp.list_tools())}["span"]
    assert tool.description.startswith("Which code emits this trace span?")
    out = asyncio.run(mcp.call_tool("span", {"name": "orders.place"}))
    text = "".join(getattr(c, "text", "") for c in (out[0] if isinstance(out, tuple) else out))
    assert "OrderService.place [Method] shop/orders.py:" in text and "tests that reach it: tests/test_orders.py" in text


def test_cli_span_text_json_and_exit_codes(shop) -> None:
    from code_intel.cli import cli

    _INDEXES.clear()
    _, _repo, db = shop
    runner = CliRunner()
    out = runner.invoke(cli, ["span", "orders.place", "--db", str(db)])
    assert out.exit_code == 0, out.output
    assert "OrderService.place [Method]" in out.output
    data = json.loads(runner.invoke(cli, ["span", "orders.validate", "--db", str(db), "--json"]).output)
    assert data["matches"][0]["symbol"]["id"] == PLACE
    listing = runner.invoke(cli, ["span", "--db", str(db)])
    assert listing.exit_code == 0 and "3 names at 3 sites" in listing.output
    assert runner.invoke(cli, ["span", "nope.nothing", "--db", str(db)]).exit_code == 2
