"""In-memory knowledge graph used as the accumulator during pipeline execution.

All pipeline stages write into a single ``KnowledgeGraph`` instance. After all
stages complete, the graph is flushed to KuzuDB via ``KuzuAdapter.bulk_load()``.
"""

from dataclasses import dataclass, field

from code_intel.constants import EdgeType
from code_intel.models import Edge, Node


@dataclass
class KnowledgeGraph:
    """In-memory accumulator for code knowledge graph nodes and edges.

    Single-threaded pipeline accumulator: writes during parsing, read-once at flush.
    No threading, locking, or index structures needed.
    """

    _nodes: dict[str, Node] = field(default_factory=dict)
    _edges: list[Edge] = field(default_factory=list)

    def add_node(self, node: Node) -> None:
        """Store node by ID. Last-write-wins for dedup (same ID overwrites)."""
        self._nodes[node.id] = node

    def add_edge(self, edge: Edge) -> None:
        """Append edge. No dedup at accumulator level."""
        self._edges.append(edge)

    def get_node(self, node_id: str) -> Node | None:
        """Look up node by ID. Returns None if not found."""
        return self._nodes.get(node_id)

    def get_edges(self, edge_type: EdgeType | None = None, source_id: str | None = None) -> list[Edge]:
        """Filter edges by type and/or source. Both filters optional. Returns all edges if no filters."""
        result = self._edges
        if edge_type is not None:
            result = [e for e in result if e.type == edge_type]
        if source_id is not None:
            result = [e for e in result if e.source_id == source_id]
        return result

    def nodes(self) -> list[Node]:
        """Return all nodes as a list."""
        return list(self._nodes.values())

    def edges(self) -> list[Edge]:
        """Return all edges as a list."""
        return list(self._edges)

    @property
    def node_count(self) -> int:
        """Number of nodes in the graph."""
        return len(self._nodes)

    @property
    def edge_count(self) -> int:
        """Number of edges in the graph."""
        return len(self._edges)
