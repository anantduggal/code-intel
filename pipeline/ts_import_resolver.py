"""Resolve TypeScript imports into graph edges with confidence scoring.

Each import is looked up in the files it can name; no name is searched for across the project.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from pathlib import Path
from typing import NotRequired, TypedDict

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, add_places
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable
from pipeline.ts_files import frontend_files
from pipeline.ts_modules import GUESSED, ModuleResolver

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
    exports = _Exports(graph, modules)
    for node in frontend_files(graph, changed_files):
        if node.metadata and "imports" in node.metadata:
            _link_imports(graph, node, node.metadata["imports"], modules, exports)
    logger.info("TS import resolver created %d edges", graph.edge_count - before)

    return graph


class _Specifier(TypedDict):
    name: str
    at: NotRequired[list[int]]  # where it is written: [line, column]
    type_only: NotRequired[bool]
    default: NotRequired[bool]  # ``import Home from './x'``: the name is this file's own


class _Import(TypedDict):
    source: str
    whole: NotRequired[bool]  # used other than by the names of its exports
    at: NotRequired[list[int]]  # where the module is written
    type_only: NotRequired[bool]
    specifiers: NotRequired[list[_Specifier]]
    reexport: NotRequired[bool]
    deferred: NotRequired[bool]
    loaded_by: NotRequired[str]


class _Exports:
    """What the files of a graph export."""

    def __init__(self, graph: KnowledgeGraph, modules: ModuleResolver) -> None:
        self._graph, self._modules = graph, modules
        self.default: dict[str, str] = {}
        self._of: dict[str, set[str]] = defaultdict(set)
        for node in graph.iter_nodes():
            marks = node.metadata or {}
            if node.kind == NodeKind.METHOD:  # it carries the marks of its class
                continue
            if marks.get("default_export"):
                self.default[node.file_path] = node.id
            if marks.get("exported"):
                self._of[node.file_path].add(node.id)

    def every(self, file: str) -> set[str]:
        """All that a file exports, with what ``export * from`` passes on."""
        reached, todo = {file}, [file]
        while todo:
            path = todo.pop()
            node = self._graph.get_node(f"{path}:{Path(path).name}:File")
            for item in (node.metadata or {}).get("imports", ()) if node is not None else ():
                if item.get("reexport") and not item.get("specifiers"):
                    found = self._modules.resolve(item["source"], path.removeprefix("frontend/"), None)
                    if found is not None and (passed := f"frontend/{found.path}") not in reached:
                        reached.add(passed)
                        todo.append(passed)
        return set().union(*(self._of.get(path, ()) for path in reached))


def _link_imports(
    graph: KnowledgeGraph,
    node: Node,
    imports: list[_Import],
    modules: ModuleResolver,
    exports: _Exports,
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
        confidence = GUESSED if resolved.guess else 0.95
        marks = {mark: True for mark in ("reexport", "deferred") if item.get(mark)}
        if resolved.guess:
            marks["guess"] = True
        metadata = {"resolution_method": resolved.how, "source_specifier": specifier, **marks}
        destination = f"{target}:{Path(target).name}:File"
        edge = Edge(source, destination, EdgeType.IMPORTS, confidence, metadata | ({"call_at": item["at"]} if "at" in item else {}))
        if target not in seen:
            seen[target] = edge
            graph.add_edge(edge)
        else:
            add_places(seen[target], edge)
            seen[target].confidence = max(seen[target].confidence, confidence)  # one sure way to a file is enough
            # What another import of the same file uses can still have come by a guess.
            seen[target].metadata.update({mark: True for mark in ("reexport", "guess") if mark in marks})
        if target in exports.default and _takes_the_default(item):
            used.add(exports.default[target])
        if item.get("whole"):
            used |= exports.every(target)
        for spec in item.get("specifiers", []):
            symbol = _find_symbol_in_file(spec["name"], target, graph)
            if symbol is None:
                continue
            is_type = spec.get("type_only", False) or item.get("type_only", False)
            kind = EdgeType.USES_TYPE if is_type else EdgeType.IMPORTS
            place = {"call_at": spec["at"]} if "at" in spec else {}
            graph.add_edge(Edge(source, symbol, kind, confidence, {"import_style": "named", **metadata, **place}))
            if not is_type:
                used.add(symbol)
    kept = {key: held for key, held in (node.metadata or {}).items() if key != "dead_code_refs"}
    node.metadata = {**kept, "dead_code_refs": sorted(used)} if used else kept  # an import is no call, but what it names is not dead


def _takes_the_default(item: _Import) -> bool:
    """Whether an import may use what the module exports as its default. The importer calls it as it likes, so no name says it:
    ``import Home from './x'``, ``export { default } from './x'``, ``import * as x``, and ``import('./x')``, which gives the whole module."""
    specifiers = item.get("specifiers", [])
    whole = item.get("loaded_by") == "import" or (not specifiers and "loaded_by" in item)
    return whole or any(spec.get("default") or spec["name"] == "default" or spec["name"].startswith("* as ") for spec in specifiers)


def imports_that_move(graph: KnowledgeGraph, before: list[Node], now: list[Node], frontend_root: Path) -> set[str]:
    """The files of *graph* with an import that leads elsewhere among the files *now* than among those *before*. A file that
    comes or goes can do that to any import: it is its target, wins over its target, or makes the answer ambiguous. No
    source is opened: the graph keeps what a file imports."""
    was, new = (ModuleResolver(frontend_root, [n.file_path.removeprefix("frontend/") for n in files]) for files in (before, now))
    moved: set[str] = set()
    for node in frontend_files(graph, None):
        importing = node.file_path.removeprefix("frontend/")
        for item in (node.metadata or {}).get("imports", []):
            asked = item["source"], importing, item.get("loaded_by")
            if was.resolve(*asked) != new.resolve(*asked):
                moved.add(node.file_path)
                break
    return moved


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
