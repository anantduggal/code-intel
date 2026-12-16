"""Create EXTENDS and IMPLEMENTS edges from class inheritance metadata.

Pipeline stage: takes a KnowledgeGraph enriched with IMPORTS edges (Phase 4)
and class node metadata (Phase 3), resolves base classes to target nodes, and
creates EXTENDS edges for concrete inheritance and IMPLEMENTS edges for
Protocol-based inheritance.

Edge semantics:
  - EXTENDS: any concrete inheritance (BaseModel, ABC, mixins, dataclasses)
  - IMPLEMENTS: only Protocol inheritance (typing.Protocol)
"""

from __future__ import annotations

import logging
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def analyze_heritage(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    repo_path: Path,
    changed_files: set[str] | None = None,
) -> KnowledgeGraph:
    """Create EXTENDS and IMPLEMENTS edges from class inheritance.

    Args:
        graph: KnowledgeGraph with nodes + IMPORTS edges from Phases 2-4.
        symbol_table: SymbolTable mapping qualified_name -> Node.
        repo_path: Absolute path to the repository root.
        changed_files: If provided, only create edges for classes in these files.
            Unchanged files' heritage edges are preserved from the previous build.

    Returns:
        The same KnowledgeGraph enriched with EXTENDS/IMPLEMENTS edges.
    """
    # Build resolution indexes (always full — resolution targets can be anywhere)
    import_name_index = _build_import_name_index(graph)
    same_file_class_index = _build_same_file_class_index(graph)
    protocol_set = _build_protocol_set(graph, import_name_index)
    external_modules = _collect_existing_externals(graph)

    extends_count = 0
    implements_count = 0

    for node in list(graph.iter_nodes()):  # snapshot: loop creates ExternalModule nodes
        if node.kind != NodeKind.CLASS:
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        base_classes: list[str] = (node.metadata or {}).get("base_classes", [])
        for base_name in base_classes:
            # Skip keyword arguments (e.g., "metaclass=ABCMeta")
            if "=" in base_name:
                continue
            base_name = base_name.split("[", 1)[0].strip()  # ``Base[int]``: a subscripted generic is still Base

            target_id = _resolve_base_class(
                base_name,
                node.file_path,
                import_name_index,
                same_file_class_index,
                external_modules,
                graph,
            )
            if target_id is None:
                continue

            # Don't create self-referential edges
            if target_id == node.id:
                continue

            # Determine edge type: IMPLEMENTS for Protocol, EXTENDS otherwise
            edge_type = _determine_edge_type(base_name, target_id, protocol_set, import_name_index, node.file_path)

            graph.add_edge(
                Edge(
                    source_id=node.id,
                    target_id=target_id,
                    type=edge_type,
                    confidence=1.0,
                    metadata={"is_direct": True},
                )
            )

            if edge_type == EdgeType.EXTENDS:
                extends_count += 1
            else:
                implements_count += 1

    logger.info(
        "Heritage analysis complete: %d EXTENDS edges, %d IMPLEMENTS edges",
        extends_count,
        implements_count,
    )

    return graph


# ---------------------------------------------------------------------------
# Index builders
# ---------------------------------------------------------------------------


def _build_import_name_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, local_name) -> target_node_id from IMPORTS edges.

    For 'from X import Y': local_name is Y (or alias if aliased).
    For 'import X.Y.Z as W': local_name is W.
    """
    index: dict[tuple[str, str], str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.IMPORTS):
        source_parts = edge.source_id.rsplit(":", 2)
        if len(source_parts) < 3:
            continue
        file_path = source_parts[0]

        alias = edge.metadata.get("alias")
        if alias:
            local_name = alias
        else:
            target_parts = edge.target_id.rsplit(":", 2)
            if len(target_parts) < 3:
                continue
            local_name = target_parts[1]

        index[(file_path, local_name)] = edge.target_id
    return index


def _build_same_file_class_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, class_name) -> class_node_id for same-file resolution."""
    index: dict[tuple[str, str], str] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.CLASS:
            index[(node.file_path, node.name)] = node.id
    return index


def _build_protocol_set(
    graph: KnowledgeGraph,
    import_name_index: dict[tuple[str, str], str],
) -> set[str]:
    """Build set of node IDs that are known Protocol classes.

    A class is a Protocol if its own base_classes contain "Protocol" or
    "typing.Protocol".
    """
    protocols: set[str] = set()
    for node in graph.iter_nodes():
        if node.kind != NodeKind.CLASS:
            continue
        base_classes: list[str] = (node.metadata or {}).get("base_classes", [])
        for base in base_classes:
            if base in ("Protocol", "typing.Protocol"):
                protocols.add(node.id)
                break
    return protocols


def _collect_existing_externals(
    graph: KnowledgeGraph,
) -> dict[str, Node]:
    """Collect existing ExternalModule nodes into dict keyed by root package name."""
    externals: dict[str, Node] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.EXTERNAL_MODULE:
            # ID format: <external>:{pkg}:ExternalModule
            parts = node.id.split(":", 2)
            if len(parts) >= 2:
                pkg = parts[1]
                externals[pkg] = node
    return externals


# ---------------------------------------------------------------------------
# Base class resolution
# ---------------------------------------------------------------------------


def _resolve_base_class(
    base_name: str,
    file_path: str,
    import_name_index: dict[tuple[str, str], str],
    same_file_class_index: dict[tuple[str, str], str],
    external_modules: dict[str, Node],
    graph: KnowledgeGraph,
) -> str | None:
    """Resolve a base class name to a node ID.

    Resolution cascade:
    1. Same-file class index
    2. Import name index
    3. Dotted name resolution (split on '.', resolve root)
    4. Fallback: create/reuse ExternalModule node
    """
    # Handle dotted names (e.g., "abc.ABC", "typing.Protocol")
    if "." in base_name:
        return _resolve_dotted_base(base_name, file_path, import_name_index, external_modules, graph)

    # 1. Same-file resolution
    target_id = same_file_class_index.get((file_path, base_name))
    if target_id is not None:
        return target_id

    # 2. Import-resolved
    target_id = import_name_index.get((file_path, base_name))
    if target_id is not None:
        return target_id

    # 3. Fallback: ExternalModule for the base name itself
    return _get_or_create_external(base_name, external_modules, graph).id


def _resolve_dotted_base(
    base_name: str,
    file_path: str,
    import_name_index: dict[tuple[str, str], str],
    external_modules: dict[str, Node],
    graph: KnowledgeGraph,
) -> str:
    """Resolve a dotted base class name (e.g., 'abc.ABC', 'models.Base').

    Split on '.', resolve the root through the import index. If the root
    resolves to an ExternalModule, return that. Otherwise, fall back to
    creating an ExternalModule for the root package.
    """
    root = base_name.split(".")[0]

    # Try import index for the root
    target_id = import_name_index.get((file_path, root))
    if target_id is not None:
        # If it resolved to an ExternalModule, return it directly
        if ":ExternalModule" in target_id:
            return target_id
        # Otherwise, the root is internal — return the imported target
        # (best we can do without deeper attribute resolution)
        return target_id

    # Fallback: ExternalModule for the root package
    return _get_or_create_external(root, external_modules, graph).id


def _get_or_create_external(
    root_package: str,
    external_modules: dict[str, Node],
    graph: KnowledgeGraph,
) -> Node:
    """Get or create an ExternalModule placeholder node."""
    if root_package in external_modules:
        return external_modules[root_package]
    node = Node(
        id=f"<external>:{root_package}:ExternalModule",
        name=root_package,
        kind=NodeKind.EXTERNAL_MODULE,
        file_path="<external>",
    )
    graph.add_node(node)
    external_modules[root_package] = node
    return node


# ---------------------------------------------------------------------------
# Protocol detection
# ---------------------------------------------------------------------------


def _determine_edge_type(
    base_name: str,
    target_id: str,
    protocol_set: set[str],
    import_name_index: dict[tuple[str, str], str],
    file_path: str,
) -> EdgeType:
    """Determine whether inheritance is EXTENDS or IMPLEMENTS.

    IMPLEMENTS only when:
    - The resolved target is in the protocol_set (i.e., it itself inherits Protocol)
    - The base name is literally "Protocol"
    - The base is a dotted "typing.Protocol"
    - The resolved target is the typing ExternalModule and the local name is "Protocol"
    """
    # Direct Protocol reference
    if base_name == "Protocol":
        return EdgeType.IMPLEMENTS

    # Dotted Protocol reference
    if base_name == "typing.Protocol":
        return EdgeType.IMPLEMENTS

    # Resolved target is a known Protocol class
    if target_id in protocol_set:
        return EdgeType.IMPLEMENTS

    # Target is the typing ExternalModule and the imported name is Protocol
    if target_id == "<external>:typing:ExternalModule":
        # Check if the local import name that resolved to typing was "Protocol"
        imported_target = import_name_index.get((file_path, "Protocol"))
        if imported_target == target_id:
            return EdgeType.IMPLEMENTS

    return EdgeType.EXTENDS
