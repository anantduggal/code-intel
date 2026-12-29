"""Resolve TypeScript imports into graph edges with confidence scoring.

Each import is looked up in the files it can name; no name is searched for across the project.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Set
from pathlib import Path
from typing import Any

from code_intel.constants import ASKED_OF_SETTINGS, INSIDE, EdgeType
from code_intel.graph import KnowledgeGraph, add_places
from code_intel.models import Edge, Node
from pipeline.languages import http_clients, ts_kept
from pipeline.symbol_table import SymbolTable
from pipeline.ts_files import frontend_files, ts_mount
from pipeline.ts_import_liveness import _find_symbol_in_file, _Import, _Lead, _leads_to, _Specifier
from pipeline.ts_modules import GUESSED, ModuleResolver
from pipeline.ts_shown import DEFAULT, EVERYBODY

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# frontend root -> the module resolver of the last resolve_ts_imports run, handed to the call tracer of the same build
# (pipeline.languages.ts_calls pops it and clears it), so no configuration is read twice.
LOADED: dict[Path, ModuleResolver] = {}


def module_resolver(graph: KnowledgeGraph, frontend_root: Path) -> ModuleResolver:
    mount = ts_mount(graph)
    return ModuleResolver(frontend_root, [node.file_path.removeprefix(mount) for node in frontend_files(graph, None)])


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
    for node in frontend_files(graph, changed_files):
        if node.metadata and "imports" in node.metadata:
            _link_imports(graph, node, node.metadata["imports"], modules)
    logger.info("TS import resolver created %d edges", graph.edge_count - before)

    return graph


def _look_up(item: _Import, importing: str, modules: ModuleResolver) -> _Lead:
    lead: _Lead = {}
    found = modules.resolve(item["source"], importing, item.get("loaded_by"))
    if found is not None:
        lead["leads_to"] = [found.path, found.how, *([modules.package_around(found.path)] if found.guess else [])]
    if not item["source"].startswith(".") and modules.is_package(item["source"], importing):
        lead["outside"] = True
    if not item["source"].startswith(".") and modules.is_dependency(item["source"], importing):
        lead["named"] = True
    return lead


_OF_SETTINGS, _FOLDERS = frozenset({"package", "places", "sources", "commonjsDefault"}), frozenset({"folders"})  # `ModuleResolver.of_settings`


def _asks_otherwise(node: Node, modules: ModuleResolver, questions: Set[str], mount: str) -> bool:
    """Whether one of these questions that the file asked beside its imports has another answer now."""
    asked, path = (node.metadata or {}).get(ASKED_OF_SETTINGS, ()), node.file_path.removeprefix(mount)
    return any(modules.of_settings(question, text, path) != answer for question, text, answer in asked if question in questions)


def _reads_otherwise(node: Node, modules: ModuleResolver, mount: str) -> bool:
    """Whether an import of the file leads elsewhere than the graph says, another text of it means something else, or the file belongs to
    another package."""
    notes, path = node.metadata or {}, node.file_path.removeprefix(mount)
    package = modules.package_around(path)
    if notes.get(INSIDE) != (path.removeprefix(f"{package}/") if package else None):
        return True
    if _asks_otherwise(node, modules, _OF_SETTINGS, mount):
        return True
    return any(_look_up(item, path, modules) != {key: item[key] for key in _LEAD if key in item} for item in notes.get("imports", []))


_LEAD = _Lead.__annotations__.keys()


def _link_imports(
    graph: KnowledgeGraph,
    node: Node,
    imports: list[_Import],
    modules: ModuleResolver,
) -> None:
    # One file-level edge per destination. Named specifiers in subsequent
    # imports of the same module can still contribute new symbol edges.
    mount = ts_mount(graph)
    seen: dict[str, Edge] = {}
    source = f"{node.file_path}:{Path(node.file_path).name}:File"
    looked_up: list[_Import] = []
    for before in imports:
        parsed = before.copy()
        parsed.pop("leads_to", None)  # of the last time, where the file was not parsed since
        parsed.pop("outside", None)
        parsed.pop("named", None)
        looked_up.append({**parsed, **_look_up(parsed, node.file_path.removeprefix(mount), modules)})
    for item in looked_up:
        if "leads_to" not in item:
            continue
        path, how, *guess = item["leads_to"]
        target = mount + path
        confidence = GUESSED if guess else 0.95
        marks = {mark: True for mark in ("reexport", "deferred") if item.get(mark)}
        if guess:
            marks["guess"] = True
        metadata = {"resolution_method": how, "source_specifier": item["source"], **marks}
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
        for spec in item.get("specifiers", []):
            symbol = _find_symbol_in_file(spec["name"], target, graph)
            if symbol is None:
                continue
            is_type = spec.get("type_only", False) or item.get("type_only", False)
            kind = EdgeType.USES_TYPE if is_type else EdgeType.IMPORTS
            place = {"call_at": spec["at"]} if "at" in spec else {}
            graph.add_edge(Edge(source, symbol, kind, confidence, {"import_style": "named", **metadata, **place}))
    node.metadata = {**(node.metadata or {}), "imports": looked_up}


def taken_from(node: Node, file: str) -> dict[str, set[str]]:
    """What the file of *node* takes from another *file*, by the module as it writes it: names, ``default``, or ``*`` for all of it."""
    imports: list[_Import] = (node.metadata or {}).get("imports", [])
    found: dict[str, set[str]] = {}
    for item in imports:
        if _leads_to(item) == file:
            names = {_taken(spec) for spec in item.get("specifiers", [])}
            all_of_it = "loaded_by" in item or (item.get("reexport") and not names)
            found.setdefault(item["source"], set()).update({EVERYBODY} if all_of_it else names)
    return found


def files_behind(notes: Mapping[str, Any]) -> dict[str, str]:
    """By what the graph keeps of a file, its *notes*: the module, as the file writes it -> the file of the project that it is."""
    imports: list[_Import] = notes.get("imports", [])
    return {item["source"]: path for item in imports if (path := _leads_to(item))}


def unknown_packages(node: Node) -> frozenset[str]:
    """The modules, as the file of *node* writes them, that are packages from outside, or of Node, and of which nobody here knows what a
    function gives. Known are ``ref`` of Vue, with what it is given, and ``axios.create``, with the address that it is given."""
    imports: list[_Import] = (node.metadata or {}).get("imports", [])
    outside = {item["source"] for item in imports if item.get("outside") and "leads_to" not in item}
    return frozenset(outside - http_clients.PACKAGES.keys() - ts_kept.PACKAGES)


def _taken(spec: _Specifier) -> str:
    if spec["name"].startswith("* as "):
        return EVERYBODY
    return DEFAULT if spec.get("default") else spec["name"]


def takes_every_export_of(node: Node, files: Set[str]) -> bool:
    """Whether the file uses one of these *files* other than by the names of what it exports."""
    imports: list[_Import] = (node.metadata or {}).get("imports", [])
    return any(item.get("whole") and _leads_to(item) in files for item in imports)


def passes_everything_on(node: Node, files: Set[str]) -> bool:
    """``export * from`` one of these *files*."""
    imports: list[_Import] = (node.metadata or {}).get("imports", [])
    return any(item.get("reexport") and not item.get("specifiers") and _leads_to(item) in files for item in imports)


def imports_that_move(graph: KnowledgeGraph, now: KnowledgeGraph, frontend_root: Path) -> tuple[set[str], set[str]]:
    """The files of the stored *graph* that have an import which leads elsewhere among the files of *now*, by the project
    settings of today, or that belong to another package. A file that comes or goes can do that to any import: it is its
    target, wins over its target, or makes the answer ambiguous; so can a ``package.json`` or a ``tsconfig.json``. No source
    is opened: the graph keeps what a file imports, and where that led.

    And those for which only the folders near them are others: what they show to who imports them stays."""
    mount = ts_mount(graph)
    modules = module_resolver(now, frontend_root)
    moved = {node.file_path for node in frontend_files(graph, None) if _reads_otherwise(node, modules, mount)}
    return moved, {node.file_path for node in frontend_files(graph, None) if _asks_otherwise(node, modules, _FOLDERS, mount)} - moved
