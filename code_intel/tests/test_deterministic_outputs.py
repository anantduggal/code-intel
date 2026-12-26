"""The tools and commands print byte-identical answers for the same graph, whatever order it was stored in.

Query results come back in storage order, so two builds of one graph (say, row inserts vs a bulk COPY) can return
ties in different orders. Golden answers and A/B runs need byte-stable outputs.
"""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP

from code_intel.advanced.overview import format_overview, overview
from code_intel.agent.augmentation import enrich_symbols
from code_intel.cli_graph.queries import callers_data, impact_data
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.explorer.app import create_serve_app
from code_intel.graph import KnowledgeGraph
from code_intel.intent.comment_extractor import _find_enclosing_symbol
from code_intel.mcp.resources import register_resources
from code_intel.mcp.serving import serving_graph
from code_intel.mcp.tools import diff_impact
from code_intel.mcp.tools.api_surface import _endpoints_matching
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.coupling import format_coupling
from code_intel.mcp.tools.detect_changes import _map_files_to_nodes
from code_intel.mcp.tools.impact import format_impact
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.models import Edge, Node
from code_intel.pr.diff import symbols_in_files
from code_intel.synthesis.assembler import _classify_and_fetch_code
from code_intel.tests.graph_fixture import whole_files

TARGET = "shop/pricing.py:apply_discount:Function"


def _node(path: str, name: str, line: int, kind: NodeKind = NodeKind.FUNCTION, is_test: bool = False,
          metadata: dict[str, str] | None = None) -> Node:
    return Node(id=f"{path}:{name}:{kind.value}", name=name.rsplit(".", 1)[-1], kind=kind, file_path=path,
                start_line=line, end_line=line + 3, qualified_name=f"{path}:{name}", is_test=is_test, metadata=metadata or {})


def _shop() -> tuple[list[Node], list[Edge]]:
    """apply_discount has many equal-confidence callers, callees, tests at two depths and a class child."""
    nodes = [_node("shop/pricing.py", "apply_discount", 10), _node("shop/pricing.py", "round_cents", 30),
             _node("shop/pricing.py", "clamp", 40), _node("shop/pricing.py", "Discount", 50, NodeKind.CLASS),
             _node("shop/pricing.py", "SeasonalDiscount", 70, NodeKind.CLASS)]
    edges = [Edge(source_id=TARGET, target_id=nodes[1].id, type=EdgeType.CALLS, confidence=0.9),
             Edge(source_id=TARGET, target_id=nodes[2].id, type=EdgeType.CALLS, confidence=0.9),
             Edge(source_id=nodes[4].id, target_id=nodes[3].id, type=EdgeType.EXTENDS, confidence=1.0)]
    # Each user of the class calls two of its methods and names the class in a type, all three equally sure.
    for name in ("amount", "label"):
        nodes.append(_node("shop/pricing.py", f"Discount.{name}", 51, NodeKind.METHOD))
        edges.append(Edge(source_id=nodes[3].id, target_id=nodes[-1].id, type=EdgeType.DEFINES, confidence=1.0))
    members = [n.id for n in nodes[-2:]]
    for i in range(6):
        user = _node("shop/users.py", f"use_{i}", 20 + i // 3, metadata={"dead_reason": "no callers"})  # three on a line
        nodes.append(user)
        edges += [Edge(source_id=user.id, target_id=m, type=EdgeType.CALLS, confidence=0.8) for m in members]
        edges.append(Edge(source_id=user.id, target_id=nodes[3].id, type=EdgeType.USES_TYPE, confidence=1.0))
        nodes.append(Node(id=f"community:{i}:Community", name="shop", kind=NodeKind.COMMUNITY, file_path=""))
        nodes.append(Node(id=f"process:{i}:Process", name="checkout", kind=NodeKind.PROCESS, file_path=""))
        nodes.append(_node("shop/api.py", f"GET /orders/{i}", 1, NodeKind.ENDPOINT))
        nodes.append(_node(f"shop/pair_{i}.py", f"pair_{i}.py", 1, NodeKind.FILE))
        edges.append(Edge(source_id="shop/pricing.py:pricing.py:File", target_id=nodes[-1].id, type=EdgeType.COUPLED_WITH, confidence=0.5))
    nodes.append(_node("shop/pricing.py", "pricing.py", 1, NodeKind.FILE))
    for i, mod in enumerate(["cart", "checkout", "orders", "invoice", "refunds", "widget"]):
        caller = _node(f"shop/{mod}.py", f"total_{mod}", 5 + i)
        nodes.append(caller)
        edges.append(Edge(source_id=caller.id, target_id=TARGET, type=EdgeType.CALLS, confidence=0.9))
        test = _node(f"tests/test_{mod}.py", f"test_{mod}_total", 3, is_test=True)
        nodes.append(test)
        edges.append(Edge(source_id=test.id, target_id=caller.id, type=EdgeType.CALLS, confidence=0.9))
    for mod in ("pricing", "discounts"):
        test = _node(f"tests/test_{mod}.py", "test_applies_discount", 8, is_test=True)
        nodes.append(test)
        edges.append(Edge(source_id=test.id, target_id=TARGET, type=EdgeType.CALLS, confidence=0.9))
    return nodes, edges


def _build(tmp: Path, seed: int) -> GraphStore:
    nodes, edges = _shop()
    rng = random.Random(seed)
    rng.shuffle(nodes)
    rng.shuffle(edges)
    g = KnowledgeGraph()
    for n in nodes:
        g.add_node(n)
    for e in edges:
        g.add_edge(e)
    with GraphStore(tmp / f"g{seed}.db") as writer:
        writer.init_db()
        writer.bulk_load(g)
    reader = _AnyOrder(tmp / f"g{seed}.db")
    reader.rng = rng
    reader.init_db(read_only=True)
    return reader


class _AnyOrder(GraphStore):
    """A database is free to return the rows of a query without ORDER BY in any order. This one does."""

    rng: random.Random

    def query(self, sql, parameters=None):
        rows = super().query(sql, parameters)
        return rows if "ORDER BY" in sql else self.rng.sample(rows, len(rows))

    def _table(self, sql, kinds):
        table = super()._table(sql, kinds)
        return table.take(self.rng.sample(range(len(table)), len(table)))


CLASS = "shop/pricing.py:Discount:Class"


def _resources(adapter: GraphStore) -> str:
    mcp = FastMCP("test")
    register_resources(mcp, adapter, "", None)

    async def read() -> list[str]:
        return [str([c.content for c in await mcp.read_resource(r.uri)]) for r in await mcp.list_resources()]

    return "\n".join(asyncio.run(read()))


def _of_a_change(adapter: GraphStore, include: list[str]) -> str:
    """diff_impact's reply for a change of the whole of pricing.py, git replaced."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(diff_impact, "_get_changed_files", lambda repo, ref: ["shop/pricing.py"])
        patch.setattr(diff_impact, "read_change", lambda graph, repo, ref: whole_files(graph, ["shop/pricing.py"]))
        return diff_impact.format_diff_impact(adapter, "/repo", "HEAD~1", 3, "", include=include)


def _dead_in_the_explorer(db: Path) -> str:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "dead_code", "arguments": {}}}
    with TestClient(create_serve_app(db), base_url="http://127.0.0.1:8000") as client:
        return client.post("/api/mcp", json=call).json()["result"]["content"][0]["text"]


def _answers(adapter: GraphStore) -> dict[str, str]:
    users = [{"id": f"shop/users.py:use_{i}:Function"} for i in range(6)]
    served = serving_graph(adapter)
    assert served is not adapter
    return {
        "impact_of_a_class": format_impact(CLASS, adapter, 3, "", include=["all"]),
        "impact_of_a_class_served": format_impact(CLASS, served, 3, "", include=["all"]),
        "impact_answer_served": format_impact_answer(CLASS, served, 3, "", symbols=None, include=["all"]),
        "impact_command": json.dumps(impact_data(adapter, CLASS), indent=1),
        "callers_command": json.dumps(callers_data(adapter, CLASS), indent=1),
        "diff_impact": _of_a_change(adapter, ["all"]),
        "grep_hook": json.dumps(enrich_symbols(adapter, [TARGET]), indent=1),
        "coupling": format_coupling(adapter, "shop/pricing.py", ""),
        "detect_changes": json.dumps(_map_files_to_nodes(adapter, ["shop/users.py"]), indent=1),
        "symbols_of_a_diff": json.dumps(symbols_in_files(adapter, ["shop/users.py"]), indent=1),
        "resources": _resources(adapter),
        "overview": format_overview(overview(adapter, "shop/pricing.py")),
        "endpoints": json.dumps(_endpoints_matching(adapter, "orders", None), indent=1),
        "symbol_of_a_comment": str(_find_enclosing_symbol(adapter, "shop/users.py", 21)),
        "code_of_a_feature": json.dumps(_classify_and_fetch_code(adapter, users), indent=1),
        "explorer_dead_code": _dead_in_the_explorer(adapter.path),
        "impact": format_impact(TARGET, adapter, 3, "", include=["all"]),
        "impact_answer": format_impact_answer(TARGET, adapter, 3, "", symbols=None, include=["all"]),
        "impact_answer_short": format_impact_answer(TARGET, adapter, 3, "", symbols=None),
        "context": format_context(TARGET, adapter, "", include_hints=False, include=["all"]),
        "context_small_limit": format_context(TARGET, adapter, "", include_hints=False, include=["callers", "callees"]),
        "callers": format_callers(TARGET, adapter, ""),
        "context_class": format_context("shop/pricing.py:Discount:Class", adapter, "", include_hints=False,
                                        include=["all"]),
    }


def test_answers_do_not_depend_on_storage_order(tmp_path):
    answers = []
    for seed in range(4):
        adapter = _build(tmp_path, seed)
        try:
            answers.append(_answers(adapter))
        finally:
            adapter.close()
    first, *others = answers
    assert {name for other in others for name in first if first[name] != other[name]} == set()


def test_tests_to_run_are_nearest_first(tmp_path):
    adapter = _build(tmp_path, 0)
    try:
        out = format_impact_answer(TARGET, adapter, 3, "", symbols=None)
        line = next(row for row in out.splitlines() if row.startswith("Tests to run"))
        listed = line.split(": ", 1)[1].split(", ")
        assert listed[:2] == ["tests/test_discounts.py", "tests/test_pricing.py"]  # depth 1, then alphabetical
    finally:
        adapter.close()


def test_callees_that_tie_on_file_and_line_keep_one_order():
    """Two callees on the same line (or both without a line) tie on (score, file, line): the id decides, not the row
    order the store returns them in, so the same one survives the limit in every build."""
    from code_intel.mcp.tools.impact import _batch_callees

    rows = [("shop/a.py:f:Function", "f", "Function", "shop/a.py", 3, 1.0),
            ("shop/a.py:g:Function", "g", "Function", "shop/a.py", 3, 1.0),
            ("shop/a.py:h:Function", "h", "Function", "shop/a.py", None, 1.0)]

    class Rows:
        def __init__(self, order):
            self.order = order

        def query(self, sql, params=None):
            return [] if "DEFINES" in sql or "metadata" in sql else list(self.order)  # no member, no interface

    import code_intel.mcp.tools.impact as impact

    original = impact._seed_members
    impact._seed_members = lambda adapter, symbol_id: []
    try:
        one = [c["id"] for c in _batch_callees(Rows(rows), "shop/b.py:main:Function", limit=2)]
        two = [c["id"] for c in _batch_callees(Rows(rows[::-1]), "shop/b.py:main:Function", limit=2)]
    finally:
        impact._seed_members = original
    assert one == two == ["shop/a.py:h:Function", "shop/a.py:f:Function"]


@pytest.mark.parametrize("kinds", [("USES_TYPE", "CALLS"), ("CALLS", "USES_TYPE")])
def test_of_equally_sure_edges_a_call_is_named_before_a_type_use(kinds):
    """The walk goes through sets of ids, so the order it meets the edges in differs between two runs on one database."""
    from code_intel.mcp.tools.impact import _traverse

    user = {"id": "shop/users.py:use:Function", "name": "use", "kind": "Function", "file_path": "shop/users.py", "start_line": 3,
            "confidence": 0.8, "is_test": False, "constructs": False, "only_a_name": False}
    edges = [{**user, "via": kind, "target_id": f"shop/pricing.py:{kind}:Method"} for kind in kinds]
    tiers = _traverse({e["target_id"] for e in edges}, 1, lambda ids: edges)
    assert [s["via"] for rows in tiers.values() for s in rows] == ["CALLS"]
