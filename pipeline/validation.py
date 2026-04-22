"""Graph quality validation and build statistics.

Provides BFS depth validation from entry point handlers through CALLS edges
and summary statistics (nodes by kind, edges by type). Used by the CLI build
command to report graph quality metrics in the BUILD SUMMARY.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict, deque
from typing import Any

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph

logger = logging.getLogger(__name__)


def _bfs_max_depth(start: str, adj: dict[str, list[str]]) -> int:
    """BFS from *start* along CALLS adjacency, returning max depth reached.

    Uses a visited set to handle cycles safely.
    """
    visited: set[str] = {start}
    queue: deque[tuple[str, int]] = deque([(start, 0)])
    max_depth = 0

    while queue:
        node, depth = queue.popleft()
        max_depth = max(max_depth, depth)
        for neighbor in adj.get(node, []):
            if neighbor not in visited:
                visited.add(neighbor)
                queue.append((neighbor, depth + 1))

    return max_depth


def validate_call_depth(graph: KnowledgeGraph) -> dict[str, Any]:
    """Validate multi-hop CALLS depth from entry point handlers.

    Traversal:
      1. Collect handler node IDs from ROUTES_TO edges (edge.target_id).
      2. Build CALLS adjacency list (source -> [targets]).
      3. BFS from each handler along CALLS edges, recording max depth.

    Returns dict with:
      - max_depth (int): deepest CALLS chain from any handler
      - avg_depth (float): average max depth across handlers
      - entry_point_count (int): number of distinct handlers found
      - has_deep_paths (bool): True if max_depth >= 2
    """
    # Step 1: find handler IDs via ROUTES_TO edges
    routes_to_edges = graph.get_edges(edge_type=EdgeType.ROUTES_TO)
    handler_ids: list[str] = [e.target_id for e in routes_to_edges]
    # Deduplicate while preserving order
    seen: set[str] = set()
    unique_handlers: list[str] = []
    for hid in handler_ids:
        if hid not in seen:
            seen.add(hid)
            unique_handlers.append(hid)

    if not unique_handlers:
        logger.warning(
            "No multi-hop CALLS paths found from entry points "
            "-- graph may be too shallow for impact analysis"
        )
        return {
            "max_depth": 0,
            "avg_depth": 0.0,
            "entry_point_count": 0,
            "has_deep_paths": False,
        }

    # Step 2: build CALLS adjacency
    calls_edges = graph.get_edges(edge_type=EdgeType.CALLS)
    adj: dict[str, list[str]] = defaultdict(list)
    for e in calls_edges:
        adj[e.source_id].append(e.target_id)

    # Step 3: BFS from each handler
    depths: list[int] = [_bfs_max_depth(h, adj) for h in unique_handlers]
    max_depth = max(depths)
    avg_depth = sum(depths) / len(depths)

    if max_depth < 2:
        logger.warning(
            "No multi-hop CALLS paths found from entry points "
            "-- graph may be too shallow for impact analysis"
        )

    return {
        "max_depth": max_depth,
        "avg_depth": avg_depth,
        "entry_point_count": len(unique_handlers),
        "has_deep_paths": max_depth >= 2,
    }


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
