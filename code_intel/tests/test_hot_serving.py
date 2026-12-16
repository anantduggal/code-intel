from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.hubs import load_hubs, save_hubs
from code_intel.mcp.tools.impact import _batch_bfs
from code_intel.models import Edge, Node


def test_reverse_closure_matches_live_bfs(tmp_path):
    graph = KnowledgeGraph()
    for name in "abcde":
        graph.add_node(Node(name, name, NodeKind.FUNCTION, "shop.py"))
    for a, b, w in (("b", "a", 0.5), ("c", "a", 1), ("d", "c", 0.7), ("e", "d", 1), ("a", "e", 1)):
        graph.add_edge(Edge(a, b, EdgeType.CALLS, w))
    db = KuzuAdapter(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    reference = _batch_bfs(db, "a", 3)
    single = _batch_bfs(db, "a", 1)
    save_hubs(graph, tmp_path)
    db.impact_hubs, db.process_names = load_hubs(tmp_path)
    assert "a" in db.impact_hubs
    for tier, symbols in _batch_bfs(db, "a", 3).items():
        assert sorted(symbols, key=lambda s: s["id"]) == sorted(reference[tier], key=lambda s: s["id"])
    assert _batch_bfs(db, "a", 1) == single


def test_hub_answer_includes_a_nested_def_owner_like_the_live_query(tmp_path):
    from code_intel.tests.graph_fixture import build_python_graph

    graph = build_python_graph(tmp_path / "repo", {
        "shop/cart.py": "def format_receipt(order):\n    return str(order)\n",
        "shop/tools.py": (
            "from shop.cart import format_receipt\n\n\n"
            "def register_tools(app):\n"
            "    @app.tool()\n"
            "    def receipt_tool(order):\n"
            "        return format_receipt(order)\n"
            "    return receipt_tool\n\n\n"
            "def print_receipt(order):\n"
            "    return format_receipt(order)\n"
        ),
    }, dead_code=False)
    target = "shop/cart.py:format_receipt:Function"
    db = KuzuAdapter(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    reference = _batch_bfs(db, target, 3)
    assert "shop/tools.py:register_tools:Function" in {s["id"] for syms in reference.values() for s in syms}
    save_hubs(graph, tmp_path)
    hubs, names = load_hubs(tmp_path)
    assert hubs is not None and target in hubs
    # The server attaches these at startup (explorer/app.py); KuzuAdapter does not declare them.
    db.impact_hubs, db.process_names = hubs, names  # type: ignore[attr-defined]
    for tier, symbols in _batch_bfs(db, target, 3).items():
        assert sorted(symbols, key=lambda s: s["id"]) == sorted(reference[tier], key=lambda s: s["id"])


def test_query_cache_belongs_to_one_server_and_excludes_literal_search(tmp_path, monkeypatch):
    import asyncio

    from code_intel.explorer.app import create_mcp_server
    from search.build import write_search_indexes
    from search.engine import SearchEngine

    monkeypatch.setenv("CODE_INTEL_TOOLS", "core,query")
    original = SearchEngine.search
    called = []
    def track(self, query, **kwargs):
        called.append(query)
        return original(self, query, **kwargs)

    monkeypatch.setattr(SearchEngine, "search", track)
    async def search(server, query, **options):
        result = await server.call_tool("query", {"query": query, "mode": "bm25", **options})
        return str(result)

    for name in ("cart", "item"):
        root = tmp_path / name
        root.mkdir()
        path = root / "graph.db"
        graph = KnowledgeGraph()
        graph.add_node(Node(name, name, NodeKind.FUNCTION, "cart.py"))
        db = KuzuAdapter(path)
        db.init_db()
        db.bulk_load(graph)
        write_search_indexes(graph, root, {name: "basket contents"}, source_roots={"": root})
        server = create_mcp_server(path, adapter=db)
        for _ in range(2):
            assert name in asyncio.run(search(server, "basket", include_hints=False))
            asyncio.run(search(server, "basket contents"))
            asyncio.run(search(server, "missingCartIdentifier"))
            asyncio.run(server.call_tool("search", {"query": "basket"}))
        asyncio.run(search(server, "basket", include_tests=False))
    assert called.count("basket") == 4
    assert called.count("basket contents") == 4
    assert called.count("missingCartIdentifier") == 4
