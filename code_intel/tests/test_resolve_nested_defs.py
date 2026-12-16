"""A nested def (``outer.inner``) never wins a bare-name lookup over a module-level def or a method, in any resolver,
and is never a name-only call target from outside its owner."""

from __future__ import annotations

import pytest

from code_intel.db import KuzuAdapter
from code_intel.tests.graph_fixture import build_python_graph

SHOP = {
    "shop/__init__.py": "",
    "shop/markup.py": "def escape(text):\n    return text\n",
    "shop/render.py": (
        "from shop.markup import escape\n\n\n"
        "def render(rows):\n"
        "    def escape(cell):\n"
        "        return str(cell)\n"
        "    return [escape(r) for r in rows]\n"
    ),
    "shop/store.py": "class Adapter:\n    def query(self, q):\n        return q\n",
    "shop/tools.py": (
        "def register_tools(app):\n"
        "    @app.tool()\n"
        "    def query(q):\n"
        "        return q\n"
        "    return query\n"
    ),
    "shop/terminal.py": (
        "_getline = None\n\n\n"
        "def getline():\n"
        "    global _getline\n"
        "    return _getline()\n"
    ),
    "shop/testing.py": (
        "def isolation():\n"
        "    def _getline():\n"
        "        return ''\n"
        "    return _getline\n"
    ),
}
ESCAPE = "shop/markup.py:escape:Function"
QUERY = "shop/store.py:Adapter.query:Method"
NESTED_QUERY = "shop/tools.py:register_tools.query:Function"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("nested-resolve")
    graph = build_python_graph(root / "repo", SHOP, dead_code=False)
    adapter = KuzuAdapter(root / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    return graph, adapter


def test_cli_resolver_prefers_module_defs_and_methods(built) -> None:
    from code_intel.cli_graph.resolve import resolve

    _, adapter = built
    assert resolve(adapter, "escape").node_id == ESCAPE
    assert resolve(adapter, "query").node_id == QUERY
    assert resolve(adapter, "register_tools.query").node_id == NESTED_QUERY


def test_trace_resolver_prefers_module_defs_and_methods(built) -> None:
    from code_intel.advanced.resolve import resolve

    _, adapter = built
    assert resolve(adapter, "escape").best.id == ESCAPE
    assert resolve(adapter, "query").best.id == QUERY


def test_symbol_index_and_mcp_resolver_prefer_module_defs_and_methods(built) -> None:
    from code_intel.mcp.resolve import resolve_symbol
    from search.symbols import SymbolIndex

    graph, adapter = built
    symbols = SymbolIndex.from_graph(graph)
    assert symbols.exact("query")[0] == QUERY
    assert symbols.exact("escape")[0] == ESCAPE
    assert resolve_symbol("query", adapter, symbols).node_id == QUERY
    assert resolve_symbol("escape", adapter, symbols).node_id == ESCAPE


def test_a_module_global_is_never_name_matched_to_a_nested_def(built) -> None:
    graph, _ = built
    calls = {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == "CALLS"}
    assert not any(t == "shop/testing.py:isolation._getline:Function" for _, t in calls)
