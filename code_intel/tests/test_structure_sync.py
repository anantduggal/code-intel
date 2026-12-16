"""sync_file_structure: the File/Folder skeleton follows a fresh walk."""

from __future__ import annotations

from code_intel.constants import EdgeType, NodeKind
from code_intel.freshness.refresh import in_backend_tree
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.invariants import check_invariants
from pipeline.structure_sync import sync_file_structure


def _get(graph: KnowledgeGraph, node_id: str) -> Node:
    """``graph.get_node`` for a node the test knows exists."""
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node


def _folder(path: str) -> Node:
    return Node(id=f"{path}:{path.rsplit('/', 1)[-1]}:Folder", name=path.rsplit("/", 1)[-1], kind=NodeKind.FOLDER,
                file_path=path)


def _file(path: str, **kw) -> Node:
    return Node(id=f"{path}:{path.rsplit('/', 1)[-1]}:File", name=path.rsplit("/", 1)[-1], kind=NodeKind.FILE,
                file_path=path, **kw)


def _walk(*paths: str) -> KnowledgeGraph:
    g = KnowledgeGraph()
    folders = set()
    for p in paths:
        parts = p.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            folders.add("/".join(parts[:i]))
    for f in sorted(folders):
        g.add_node(_folder(f))
        if "/" in f:
            g.add_edge(Edge(_folder(f.rsplit("/", 1)[0]).id, _folder(f).id, EdgeType.CONTAINS))
    for p in paths:
        g.add_node(_file(p))
        if "/" in p:
            g.add_edge(Edge(_folder(p.rsplit("/", 1)[0]).id, _file(p).id, EdgeType.CONTAINS))
    return g


def test_new_folder_deleted_file_and_scope() -> None:
    graph = _walk("shop/cart/cart.py", "shop/products/pricing.py")
    graph.add_node(Node(id="shop/products/pricing.py:price:Function", name="price", kind=NodeKind.FUNCTION,
                        file_path="shop/products/pricing.py"))
    graph.get_node("shop/cart/cart.py:cart.py:File").line_count = 42  # what the stored graph had
    # Out of scope (a sibling tree the walk does not cover): must be left alone.
    graph.add_node(_folder("frontend"))
    graph.add_node(_folder("frontend/src"))
    graph.add_edge(Edge(_folder("frontend").id, _folder("frontend/src").id, EdgeType.CONTAINS))
    # pricing.py deleted, invoice/render.py added in a new folder.
    walk = _walk("shop/cart/cart.py", "shop/invoice/render.py")
    _get(walk, "shop/cart/cart.py:cart.py:File").line_count = 57  # the file grew; the walk reads it from disk
    graph.remove_nodes_for_files({"shop/products/pricing.py"})

    stats = sync_file_structure(graph, walk, in_scope=in_backend_tree)

    assert graph.get_node("shop/invoice:invoice:Folder") is not None
    assert graph.get_node("shop/products:products:Folder") is None
    assert graph.get_node("frontend/src:src:Folder") is not None
    assert ("frontend:frontend:Folder", "frontend/src:src:Folder") in {(e.source_id, e.target_id) for e in graph.iter_edges()}
    # The walk owns File size_bytes/line_count, as in a full build (file_walker counts them), so a kept file takes
    # the walk's value; an edit that only grows a file (YAML, docs) otherwise leaves both stale.
    assert graph.get_node("shop/cart/cart.py:cart.py:File").line_count == 57
    contains = {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == EdgeType.CONTAINS}
    assert ("shop:shop:Folder", "shop/invoice:invoice:Folder") in contains
    assert ("shop/invoice:invoice:Folder", "shop/invoice/render.py:render.py:File") in contains
    assert not any("pricing" in t for _, t in contains)
    assert stats["removed_nodes"] == 1 and stats["added_nodes"] == 2  # invoice Folder + render.py File
    assert check_invariants(graph) == []


def test_idempotent() -> None:
    graph = _walk("shop/cart/cart.py", "README.md")
    walk = _walk("shop/cart/cart.py", "README.md")
    sync_file_structure(graph, walk, in_scope=lambda p: True)
    before = sorted((e.source_id, e.target_id) for e in graph.iter_edges())
    stats = sync_file_structure(graph, walk, in_scope=lambda p: True)
    after = sorted((e.source_id, e.target_id) for e in graph.iter_edges())
    assert before == after
    assert stats["removed_nodes"] == 0 and stats["added_nodes"] == 0
