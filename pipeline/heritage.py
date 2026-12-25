"""Create EXTENDS and IMPLEMENTS edges from class inheritance metadata.

Pipeline stage: takes a KnowledgeGraph enriched with IMPORTS edges (Phase 4)
and class node metadata (Phase 3), resolves base classes to target nodes, and
creates EXTENDS edges for concrete inheritance and IMPLEMENTS edges for
Protocol-based inheritance. A base class name resolves through pipeline.type_names,
as an annotation and a call's receiver do.

Edge semantics:
  - EXTENDS: any concrete inheritance (BaseModel, ABC, mixins, dataclasses)
  - IMPLEMENTS: only Protocol inheritance (typing.Protocol)
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.symbol_table import SymbolTable
from pipeline.type_names import TypeNames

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
    # Resolution reads the whole graph: a base class can be defined anywhere
    names = TypeNames(graph, repo_path)
    protocol_set = _build_protocol_set(graph)

    extends_count = 0
    implements_count = 0

    for node in list(graph.iter_nodes()):  # snapshot: loop creates ExternalModule nodes
        if node.kind != NodeKind.CLASS:
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        base_classes: list[str] = (node.metadata or {}).get("base_classes", [])
        for place, base_name in enumerate(base_classes):
            # Skip keyword arguments (e.g., "metaclass=ABCMeta")
            if "=" in base_name:
                continue
            base_name = base_name.split("[", 1)[0].strip()  # ``Base[int]``: a subscripted generic is still Base

            for target_id, confidence in names.resolve(base_name, node, runs_in_order=True).items():
                # Don't create self-referential edges
                if target_id == node.id:
                    continue

                # Determine edge type: IMPLEMENTS for Protocol, EXTENDS otherwise
                edge_type = _determine_edge_type(base_name, target_id, protocol_set, names.imports, node.file_path)

                graph.add_edge(
                    Edge(
                        source_id=node.id,
                        target_id=target_id,
                        type=edge_type,
                        confidence=confidence,
                        metadata={"is_direct": True} | ({"place": place} if len(base_classes) > 1 else {}),
                    )
                )

                if edge_type == EdgeType.EXTENDS:
                    extends_count += 1
                else:
                    implements_count += 1

    names.record_sources()
    logger.info(
        "Heritage analysis complete: %d EXTENDS edges, %d IMPLEMENTS edges",
        extends_count,
        implements_count,
    )

    return graph


# ---------------------------------------------------------------------------
# Protocol detection
# ---------------------------------------------------------------------------


def _build_protocol_set(graph: KnowledgeGraph) -> set[str]:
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


def _determine_edge_type(
    base_name: str,
    target_id: str,
    protocol_set: set[str],
    import_name_index: Mapping[tuple[str, str], str],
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
