"""A small call graph in a built index (search indexes + read-only-openable KuzuDB) for MCP tool tests."""

from __future__ import annotations

import gc
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from search.build import write_search_indexes
from search.text_repr import generate_text_representations


def _fn(path: str, name: str, line: int, kind: NodeKind = NodeKind.FUNCTION, **kw) -> Node:
    return Node(id=f"{path}:{name}:{kind.value}", name=name.split(".")[-1], kind=kind, file_path=path,
                start_line=line, end_line=line + 4, qualified_name=f"{path}:{name}", **kw)


def build_mcp_db(tmp_path: Path) -> Path:
    """checkout -> apply_discount, quick_checkout -> checkout, test_checkout -> checkout; Cart.save and Order.save."""
    g = KnowledgeGraph()
    nodes = [
        _fn("shop/cart.py", "apply_discount", 10, docstring="Apply a discount code to an order total."),
        _fn("shop/checkout.py", "checkout", 3),
        _fn("shop/checkout.py", "quick_checkout", 20),
        _fn("shop/cart.py", "Cart", 30, kind=NodeKind.CLASS),
        _fn("shop/cart.py", "Cart.save", 40, kind=NodeKind.METHOD),
        _fn("shop/orders.py", "Order.save", 12, kind=NodeKind.METHOD),
        _fn("tests/test_checkout.py", "test_checkout", 5, is_test=True),
    ]
    for n in nodes:
        g.add_node(n)
    for src, dst in [("checkout", "apply_discount"), ("quick_checkout", "checkout"), ("test_checkout", "checkout")]:
        s = next(n for n in nodes if n.name == src)
        d = next(n for n in nodes if n.name == dst)
        g.add_edge(Edge(source_id=s.id, target_id=d.id, type=EdgeType.CALLS, confidence=0.95))
    path = tmp_path / "repo" / ".code-intel" / "graph.db"
    path.parent.mkdir(parents=True)
    write_search_indexes(g, path.parent, generate_text_representations(g))
    writer = KuzuAdapter(path)
    writer.init_db()
    writer.bulk_load(g)
    writer._conn.close()
    writer._db.close()
    return path


@pytest.fixture(autouse=False)
def release_databases():
    """Collect test servers after each test. Each open Kuzu database reserves ~8 TB of address space, and a server
    keeps its database alive through reference cycles in its tool closures, so a few dozen uncollected servers
    exhaust the process's address space ("Mmap for size 8796093022208 failed")."""
    yield
    gc.collect()
