"""Nested defs are their own Function nodes (``outer.inner``): their calls come from them, a bare call to one
resolves to it, the owner keeps it alive, and impact walks from it to its owner. Defs under module-level
``if``/``try`` are ordinary module functions."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_python_graph

FLOW = (
    "from shop.cart import add_item, format_receipt\n\n\n"
    "def register_checkout_tools(app):\n"
    "    @app.tool()\n"
    "    def checkout_tool(order):\n"
    "        return format_receipt(order)\n"
    "\n"
    "    def retry(order):\n"
    "        def once():\n"
    "            return add_item(order)\n"
    "        return once()\n"
    "\n"
    "    retry(None)\n"
    "    return checkout_tool\n"
    "\n\n"
    "class Checkout:\n"
    "    def run(self, order):\n"
    "        def step():\n"
    "            return self.finish(order)\n"
    "        return step()\n"
    "\n"
    "    def finish(self, order):\n"
    "        return order\n"
    "\n\n"
    "try:\n"
    "    from shop.fast import fast_total\n"
    "except ImportError:\n"
    "    def fast_total(order):\n"
    "        return add_item(order)\n"
)
ONLY_REGISTERED = FLOW.replace("    return checkout_tool\n", "")
CART = "def add_item(order):\n    return order\n\n\ndef format_receipt(order):\n    return str(order)\n"
OUTER = "shop/flow.py:register_checkout_tools:Function"
TOOL = "shop/flow.py:register_checkout_tools.checkout_tool:Function"
RETRY = "shop/flow.py:register_checkout_tools.retry:Function"
ONCE = "shop/flow.py:register_checkout_tools.retry.once:Function"
STEP = "shop/flow.py:Checkout.run.step:Function"


def _graph(tmp_path: Path, dead_code: bool = False, flow: str = FLOW):
    return build_python_graph(tmp_path, {"shop/flow.py": flow, "shop/cart.py": CART}, dead_code=dead_code)


def _calls(graph) -> set[tuple[str, str]]:
    return {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == "CALLS"}


def test_nested_defs_are_nodes_defined_by_their_owner(tmp_path: Path) -> None:
    g = _graph(tmp_path)
    for nid, owner in ((TOOL, OUTER), (RETRY, OUTER), (ONCE, RETRY), (STEP, "shop/flow.py:Checkout.run:Method")):
        node = g.get_node(nid)
        assert node is not None and (node.metadata or {}).get("nested_in") == owner
        assert (owner, nid) in {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == "DEFINES"}
    assert g.get_node("shop/flow.py:fast_total:Function") is not None  # a def under module-level try/except


def test_calls_come_from_the_nested_def_and_bare_calls_reach_it(tmp_path: Path) -> None:
    calls = _calls(_graph(tmp_path))
    assert (TOOL, "shop/cart.py:format_receipt:Function") in calls
    assert (OUTER, "shop/cart.py:format_receipt:Function") not in calls
    assert (ONCE, "shop/cart.py:add_item:Function") in calls
    assert (OUTER, RETRY) in calls and (RETRY, ONCE) in calls
    assert (STEP, "shop/flow.py:Checkout.finish:Method") in calls  # self from the enclosing method (closure)
    assert ("shop/flow.py:fast_total:Function", "shop/cart.py:add_item:Function") in calls
    # the decorator runs in the owner's scope, when the def executes
    assert not any(src == TOOL and "tool" in dst for src, dst in calls)


def test_a_module_level_call_never_binds_to_a_nested_def(tmp_path: Path) -> None:
    g = build_python_graph(tmp_path, {"shop/flow.py": FLOW + "\n\nretry(None)\n", "shop/cart.py": CART}, dead_code=False)
    assert ("shop/flow.py:flow.py:File", RETRY) not in _calls(g)


def test_a_registered_closure_lives_with_its_owner(tmp_path: Path) -> None:
    g = build_python_graph(
        tmp_path,
        {
            "shop/flow.py": FLOW,
            "shop/cart.py": CART,
            "shop/main.py": "from shop.flow import register_checkout_tools\n\nregister_checkout_tools(None)\n",
        },
        dead_code=True,
    )
    node = g.get_node(TOOL)
    assert node is not None and (node.metadata or {}).get("dead_status") == "alive"


@pytest.mark.parametrize(("flow", "via"), [(FLOW, "REFERENCES"), (ONLY_REGISTERED, "DEFINES")], ids=["returned", "only registered"])
def test_impact_on_a_callee_names_the_nested_def_then_its_owner(tmp_path: Path, flow: str, via: str) -> None:
    from code_intel.db import GraphStore
    from code_intel.mcp.tools.impact import _batch_bfs

    g = _graph(tmp_path / "repo", flow=flow)
    adapter = GraphStore(tmp_path / "impact.db")
    adapter.init_db()
    adapter.bulk_load(g)
    affected = {s["id"]: s for syms in _batch_bfs(adapter, "shop/cart.py:format_receipt:Function", max_depth=3).values() for s in syms}
    assert affected[TOOL]["depth"] == 1
    assert affected[OUTER]["depth"] == 2 and affected[OUTER]["via"] == via


def test_served_impact_follows_a_nested_def_like_the_database(tmp_path: Path) -> None:
    """The in-memory snapshot the MCP server answers from applies the same nested-def rule as the query of the store."""
    from code_intel.db import GraphStore
    from code_intel.mcp.serving import ServingGraph
    from code_intel.mcp.tools.impact import _batch_bfs, format_impact
    from code_intel.mcp.tools.impact_answer import format_impact_answer

    g = _graph(tmp_path / "repo", flow=ONLY_REGISTERED)
    with GraphStore(tmp_path / "served.db") as db:
        db.init_db()
        db.bulk_load(g)
        snap = ServingGraph(db)
        served = {s["id"]: s for syms in _batch_bfs(snap, "shop/cart.py:format_receipt:Function", 3).values() for s in syms}
        assert served[OUTER]["via"] == "DEFINES" and served[OUTER]["depth"] == 2
        for sid in ("shop/cart.py:format_receipt:Function", "shop/cart.py:add_item:Function", TOOL, RETRY, ONCE):
            assert format_impact_answer(sid, snap, 3) == format_impact_answer(sid, db, 3), sid
            assert format_impact(sid, snap, 3, "") == format_impact(sid, db, 3, ""), sid


def test_defs_under_except_star_and_module_loops_are_module_functions(tmp_path: Path) -> None:
    g = build_python_graph(
        tmp_path,
        {
            "shop/compat.py": (
                "try:\n"
                "    from fastjson import loads\n"
                "except* ImportError:\n"
                "    def loads(text):\n"
                "        return text\n"
                "\n"
                "for _name in ('a',):\n"
                "    def make_widget():\n"
                "        return _name\n"
            )
        },
        dead_code=False,
    )
    assert g.get_node("shop/compat.py:loads:Function") is not None
    assert g.get_node("shop/compat.py:make_widget:Function") is not None
