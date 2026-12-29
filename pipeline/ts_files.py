"""Select file nodes from a mounted TypeScript or JavaScript repository."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.ts_file_walker import is_ts
from pipeline.workspace_graph import FRONTEND, movable_path

_MOUNT = FRONTEND + "/"


class OwnTypeScript(KnowledgeGraph):
    """Index the repository's TS/JS nodes at their real paths. Every row belongs to the original graph.

    Edges belong to their sources. A target in another language keeps its id but is not a TS declaration.
    Requests have scheme ids, so look them up by the file that sent them.
    """

    def __init__(self, graph: KnowledgeGraph) -> None:
        super().__init__()
        self.graph = graph
        self._nodes = {node.id: node for node in graph.iter_nodes() if belongs(node) and movable_path(node.file_path)}
        files = {n.file_path for n in self.iter_nodes() if n.kind == NodeKind.FILE}
        self._nodes.update((n.id, n) for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL and n.file_path in files)

    def add_node(self, node: Node) -> None:
        if node.metadata and "repo" in node.metadata:
            del node.metadata["repo"]  # the parser tags new symbols for the separate frontend
            if not node.metadata:
                node.metadata = None
        self.graph.add_node(node)
        super().add_node(node)

    def remove_nodes(self, node_ids: set[str]) -> int:
        self.graph.remove_nodes(node_ids & self._nodes.keys())
        return super().remove_nodes(node_ids)

    def iter_edges(self) -> Iterator[Edge]:
        return (edge for edge in self.graph.iter_edges() if edge.source_id in self._nodes)

    def get_edges(self, edge_type: EdgeType | None = None, source_id: str | None = None) -> list[Edge]:
        return [edge for edge in self.graph.get_edges(edge_type, source_id) if edge.source_id in self._nodes]

    def add_edge(self, edge: Edge) -> None:
        self.graph.add_edge(edge)

    def remove_edges(self, edges: list[Edge]) -> int:
        return self.graph.remove_edges(edges)

    def remove_edges_for_targets(self, target_ids: set[str]) -> int:
        """Remove incoming links in every language when a published TS target goes away."""
        return self.graph.remove_edges_for_targets(target_ids)

    def edges(self) -> list[Edge]:
        return list(self.iter_edges())

    @property
    def edge_count(self) -> int:
        return sum(1 for _ in self.iter_edges())


def belongs(node: Node) -> bool:
    return node.kind != NodeKind.FOLDER and is_ts(node) and node.id.startswith(f"{node.file_path}:")


def note_prefix(graph: KnowledgeGraph) -> str:
    """TypeScript base-class, accessor and member notes have always held mounted ids, even after a join at real paths."""
    return _MOUNT if isinstance(graph, OwnTypeScript) else ""


def ts_mount(graph: KnowledgeGraph) -> str:
    return "" if isinstance(graph, OwnTypeScript) else _MOUNT


def frontend_files(graph: KnowledgeGraph, changed_files: set[str] | None) -> list[Node]:
    """Snapshot TS/JS files before parsing adds new nodes to the same graph.

    Other languages can share the mount. The walker records the language on
    scripts without a suffix. Preserve walk order for a full build and probe
    the canonical file IDs in path order for an update.
    """
    mount = ts_mount(graph)
    if changed_files is None:
        return [node for node in graph.iter_nodes() if node.kind == NodeKind.FILE and node.file_path.startswith(mount) and is_ts(node)]

    files = []
    for path in sorted(changed_files):
        if path.startswith(mount):
            node = graph.get_node(f"{path}:{Path(path).name}:File")
            if node is not None and is_ts(node):
                files.append(node)
    return files
