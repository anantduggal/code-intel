"""Select file nodes from a mounted TypeScript or JavaScript repository."""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node


def frontend_files(graph: KnowledgeGraph, changed_files: set[str] | None) -> list[Node]:
    """Snapshot frontend files before parsing adds new nodes to the same graph.

    A full build preserves walk order. An incremental build probes the canonical
    file IDs in path order, skipping deleted files and paths outside the mount.
    """
    if changed_files is None:
        return [node for node in graph.iter_nodes() if node.kind == NodeKind.FILE and node.file_path.startswith("frontend/")]

    files = []
    for path in sorted(changed_files):
        if path.startswith("frontend/"):
            node = graph.get_node(f"{path}:{Path(path).name}:File")
            if node is not None:
                files.append(node)
    return files
