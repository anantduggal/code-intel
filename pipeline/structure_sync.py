"""Reconcile the File/Folder skeleton of a graph with a fresh file walk.

The folder tree is global but cheap: one ``git ls-files`` walk. An incremental
build that patches it per changed file misses cases (a new folder has no
parent CONTAINS edge; a deleted file leaves its folder's CONTAINS edge
dangling; a non-source file never appears). Rebuilding the skeleton from the
walk on every incremental build makes it identical to a full build's.
"""

from __future__ import annotations

from collections.abc import Callable

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph

_SKELETON_KINDS = (NodeKind.FILE, NodeKind.FOLDER)


def sync_file_structure(
    graph: KnowledgeGraph,
    walk: KnowledgeGraph,
    in_scope: Callable[[str], bool],
) -> dict[str, int]:
    """Make ``graph``'s File/Folder nodes and CONTAINS edges match ``walk`` within scope.

    Args:
        graph: The graph being updated in place.
        walk: A fresh walk (File/Folder nodes + CONTAINS edges) of the same tree.
        in_scope: Predicate on a node's file_path selecting the part of the graph
            the walk covers (e.g. the backend tree, not a sibling frontend).

    Refresh file sizes and line counts while retaining parser enrichment.
    Add missing entries from the walk. Skeleton nodes the walk no
    longer has are removed together with every edge touching them.

    Returns:
        Counts: removed_nodes, added_nodes, removed_contains, added_contains.
    """
    walk_nodes = {n.id: n for n in walk.iter_nodes() if n.kind in _SKELETON_KINDS}

    stale = {
        n.id
        for n in graph.iter_nodes()
        if n.kind in _SKELETON_KINDS and in_scope(n.file_path) and n.id not in walk_nodes
    }
    for nid in stale:
        graph._nodes.pop(nid, None)

    added = 0
    for nid, node in walk_nodes.items():
        existing = graph.get_node(nid)
        if existing is None:
            graph.add_node(node)
            added += 1
        elif node.kind == NodeKind.FILE:
            existing.size_bytes = node.size_bytes
            existing.line_count = node.line_count

    def _scoped_contains(e) -> bool:
        if e.type != EdgeType.CONTAINS:
            return False
        src = graph.get_node(e.source_id)
        return src is None or (src.kind == NodeKind.FOLDER and in_scope(src.file_path))

    before = len(graph._edges)
    graph._edges = [
        e for e in graph._edges if not _scoped_contains(e) and e.source_id not in stale and e.target_id not in stale
    ]
    removed_contains = before - len(graph._edges)

    node_ids = graph.node_ids()
    added_contains = 0
    for e in walk.iter_edges():
        if e.type == EdgeType.CONTAINS and e.source_id in node_ids and e.target_id in node_ids:
            graph.add_edge(e)
            added_contains += 1

    return {
        "removed_nodes": len(stale),
        "added_nodes": added,
        "removed_contains": removed_contains,
        "added_contains": added_contains,
    }
