"""Build statistics: nodes by kind and edges by type, for the summary that a build prints."""

from __future__ import annotations

from collections import Counter

from code_intel.graph import KnowledgeGraph


def compute_build_stats(graph: KnowledgeGraph) -> dict[str, dict[str, int]]:
    """Compute summary statistics for the built graph.

    Returns dict with:
      - nodes_by_kind: {kind_value: count, ...}
      - edges_by_type: {type_value: count, ...}
    """
    nodes_by_kind = dict(Counter(n.kind.value for n in graph.iter_nodes()))
    edges_by_type = dict(Counter(e.type.value for e in graph.edges()))

    return {
        "nodes_by_kind": nodes_by_kind,
        "edges_by_type": edges_by_type,
    }
