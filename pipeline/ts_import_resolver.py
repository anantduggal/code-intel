"""Resolve TypeScript imports into graph edges with confidence scoring.

Ordinary imports use direct file probes. Only JSX and hook placeholders
require a name search across the frontend graph.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import NotRequired, TypedDict

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable
from pipeline.ts_files import frontend_files
from pipeline.ts_modules import ModuleResolver

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# frontend root -> the module resolver of the last resolve_ts_imports run, handed to the call tracer of the same build
# (pipeline.languages.ts_calls pops it and clears it), so no configuration is read twice.
LOADED: dict[Path, ModuleResolver] = {}


def module_resolver(graph: KnowledgeGraph, frontend_root: Path) -> ModuleResolver:
    return ModuleResolver(frontend_root, [node.file_path.removeprefix("frontend/") for node in frontend_files(graph, None)])


def resolve_ts_imports(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    frontend_root: Path,
    changed_files: set[str] | None = None,
) -> KnowledgeGraph:
    """Resolve TS imports and create IMPORTS/CALLS/USES_TYPE edges.

    Two passes:
    1. Resolve each File node's import metadata to edges
    2. Patch ``__unresolved__`` targets from Phase 37

    Args:
        graph: KnowledgeGraph with File/Folder + symbol nodes.
        symbol_table: SymbolTable mapping qualified_name -> Node.
        frontend_root: Absolute path to the Frontend repository root.

    Returns:
        The enriched KnowledgeGraph with IMPORTS/CALLS/USES_TYPE edges.
    """
    if not frontend_root.exists():
        logger.warning("Frontend root not found at %s, skipping TS import resolution", frontend_root)
        return graph

    modules = LOADED[frontend_root.resolve()] = module_resolver(graph, frontend_root)

    before = graph.edge_count
    for node in frontend_files(graph, changed_files):
        if node.metadata and "imports" in node.metadata:
            _link_imports(graph, node, node.metadata["imports"], modules)
    logger.info("TS import resolver created %d edges", graph.edge_count - before)

    resolved_count, total_count = _patch_unresolved_targets(graph)
    if total_count > 0:
        pct = (resolved_count / total_count) * 100
        logger.info("Resolved %d of %d unresolved targets (%.0f%%)", resolved_count, total_count, pct)

    return graph


class _Specifier(TypedDict):
    name: str
    type_only: NotRequired[bool]


class _Import(TypedDict):
    source: str
    type_only: NotRequired[bool]
    specifiers: NotRequired[list[_Specifier]]
    reexport: NotRequired[bool]
    deferred: NotRequired[bool]
    loaded_by: NotRequired[str]


def _link_imports(
    graph: KnowledgeGraph,
    node: Node,
    imports: list[_Import],
    modules: ModuleResolver,
) -> None:
    # One file-level edge per destination. Named specifiers in subsequent
    # imports of the same module can still contribute new symbol edges.
    seen: dict[str, Edge] = {}
    used: set[str] = set()
    source = f"{node.file_path}:{Path(node.file_path).name}:File"
    for item in imports:
        specifier = item["source"]
        resolved = modules.resolve(specifier, node.file_path.removeprefix("frontend/"), item.get("loaded_by"))
        if resolved is None:
            continue
        target = f"frontend/{resolved.path}"
        confidence = 0.5 if modules.is_guess(node.file_path.removeprefix("frontend/"), resolved.path) else 0.95
        marks = {mark: True for mark in ("reexport", "deferred") if item.get(mark)}
        metadata = {"resolution_method": resolved.how, "source_specifier": specifier, **marks}
        if target not in seen:
            destination = f"{target}:{Path(target).name}:File"
            seen[target] = Edge(source, destination, EdgeType.IMPORTS, confidence, dict(metadata))
            graph.add_edge(seen[target])
        elif "reexport" in marks:
            seen[target].metadata["reexport"] = True
        for spec in item.get("specifiers", []):
            symbol = _find_symbol_in_file(spec["name"], target, graph)
            if symbol is None:
                continue
            is_type = spec.get("type_only", False) or item.get("type_only", False)
            kind = EdgeType.USES_TYPE if is_type else EdgeType.IMPORTS
            graph.add_edge(Edge(source, symbol, kind, confidence, {"import_style": "named", **metadata}))
            if not is_type:
                used.add(symbol)
    kept = {key: held for key, held in (node.metadata or {}).items() if key != "dead_code_refs"}
    node.metadata = {**kept, "dead_code_refs": sorted(used)} if used else kept  # an import is no call, but what it names is not dead


# ---------------------------------------------------------------------------
# Index builders (Pass 1)
# ---------------------------------------------------------------------------


def _build_suffix_index(graph: KnowledgeGraph) -> dict[str, list[str]]:
    """Build basename/stem -> [full file paths] index for O(1) suffix lookup.

    Indexes all frontend/ File nodes by both their full filename (e.g., ``Button.tsx``)
    and their stem (e.g., ``Button``). Stems named ``index`` are skipped (too common).

    Returns:
        Dict mapping suffix keys to lists of full ``frontend/`` file paths.
    """
    index: dict[str, list[str]] = {}
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.file_path.startswith("frontend/"):
            continue
        basename = Path(node.file_path).name
        index.setdefault(basename, []).append(node.file_path)
        # Also index without extension for extensionless imports
        stem = Path(node.file_path).stem
        if stem != "index":
            index.setdefault(stem, []).append(node.file_path)
    return index


# Node kinds to probe when looking up a symbol in a file
_SYMBOL_KINDS = [
    NodeKind.FUNCTION,
    NodeKind.COMPONENT,
    NodeKind.HOOK,
    NodeKind.CLASS,
    NodeKind.INTERFACE,
    NodeKind.TYPE_ALIAS,
    NodeKind.CONSTANT,
    NodeKind.ENUM,
]


def _find_symbol_in_file(symbol_name: str, target_file: str, graph: KnowledgeGraph) -> str | None:
    """Find a symbol node ID in the target file by probing all possible NodeKinds.

    Constructs candidate IDs like ``{target_file}:{symbol_name}:{kind}`` and
    checks each against the graph until a match is found.

    Returns:
        The node ID string if found, or None.
    """
    for kind in _SYMBOL_KINDS:
        candidate_id = f"{target_file}:{symbol_name}:{kind.value}"
        if graph.get_node(candidate_id):
            return candidate_id
    return None


def _build_name_index(graph: KnowledgeGraph) -> dict[str, list[str]]:
    """Build symbol name -> [node IDs] index for O(1) name lookup.

    Indexes all frontend/ non-File nodes by their name. Replaces the O(n) full
    graph scan in the old ``_resolve_symbol_by_name`` fallback.
    """
    index: dict[str, list[str]] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE or not node.file_path.startswith("frontend/"):
            continue
        index.setdefault(node.name, []).append(node.id)
    return index


def _patch_unresolved_targets(
    graph: KnowledgeGraph,
    suffix_index: dict[str, list[str]] | None = None,
) -> tuple[int, int]:
    """Return the number of placeholder edges resolved and the number examined."""
    prefix = "__unresolved__:"
    pending = [edge for edge in graph.iter_edges() if edge.target_id.startswith(prefix)]
    if not pending:
        return 0, 0

    # Direct module imports probe file IDs and never need a symbol-name index.
    # Only a parser placeholder justifies scanning the full frontend graph.
    if suffix_index is None:
        suffix_index = _build_suffix_index(graph)
    name_index = _build_name_index(graph)
    resolved = 0
    for edge in pending:
        symbol_name = edge.target_id.removeprefix(prefix)
        resolved_id = _resolve_symbol_by_name(symbol_name, suffix_index, name_index, graph)
        # The TS call tracer re-resolves these sites through the file's imports and drops a name match it disagrees
        # with (pipeline/languages/ts_calls.py).
        edge.metadata = {**(edge.metadata or {}), "placeholder_name": symbol_name}
        if resolved_id:
            edge.target_id = resolved_id
            resolved += 1
        else:
            logger.debug("Unresolved target stays dangling: __unresolved__:%s", symbol_name)

    return resolved, len(pending)


def _resolve_symbol_by_name(
    symbol_name: str,
    suffix_index: dict[str, list[str]],
    name_index: dict[str, list[str]],
    graph: KnowledgeGraph,
) -> str | None:
    """Resolve a symbol name to a node ID using suffix index, then name index.

    Two-tier lookup:
    1. Suffix index: find files whose stem matches, then probe for the symbol in those files
    2. Name index: O(1) lookup by symbol name across all frontend nodes (replaces O(n) scan)
    """
    # Tier 1: suffix index (file stem -> file path -> symbol probe)
    candidate_files = suffix_index.get(symbol_name, [])
    for file_path in candidate_files:
        found = _find_symbol_in_file(symbol_name, file_path, graph)
        if found:
            return found

    # Tier 2: name index (O(1) lookup by symbol name)
    candidates = name_index.get(symbol_name)
    if candidates:
        return candidates[0]

    return None
