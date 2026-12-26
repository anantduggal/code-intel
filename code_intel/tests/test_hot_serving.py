from code_intel.constants import NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node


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
        db = GraphStore(path)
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
