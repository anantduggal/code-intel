"""Resolve TypeScript imports into graph edges with confidence scoring.

Each import is looked up in the files it can name; no name is searched for across the project.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Set
from functools import cache
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from code_intel.constants import ASKED_OF_SETTINGS, INSIDE, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, add_places
from code_intel.models import Edge, Node
from pipeline.languages import http_clients, ts_kept
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import is_ts
from pipeline.ts_files import frontend_files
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
    for node in frontend_files(graph, changed_files):
        if node.metadata and "imports" in node.metadata:
            _link_imports(graph, node, node.metadata["imports"], modules)
    logger.info("TS import resolver created %d edges", graph.edge_count - before)

    return graph


class _Specifier(TypedDict):
    name: str
    at: NotRequired[list[int]]  # where it is written: [line, column]
    type_only: NotRequired[bool]
    default: NotRequired[bool]  # ``import Home from './x'``: the name is this file's own


class _Lead(TypedDict, total=False):
    """What the graph keeps of an import's lookup: an update looks it up again where a file or a project setting changed."""

    leads_to: list[str]  # the file, the way it was found and, for a guess, that file's package (``ts_calls.is_guess`` asks for it)
    outside: bool  # it means a package from outside, or a module of Node
    named: bool  # and a package.json around the file names it


class _Import(_Lead):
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

    def __init__(self, graph: KnowledgeGraph, imports: Mapping[str, list[tuple[str, _Import]]]) -> None:
        self._imports = imports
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
            for target, item in self._imports.get(path, ()):
                if item.get("reexport") and not item.get("specifiers") and target not in reached:
                    reached.add(target)
                    todo.append(target)
        return set().union(*(self._of.get(path, ()) for path in reached))


def import_liveness(graph: KnowledgeGraph, files: Iterable[Node], mounts: Iterable[str] = ()) -> Iterator[tuple[str, str]]:
    """The current symbol IDs kept alive by the already resolved imports of each TypeScript file."""
    prefixes = tuple(mount for mount in mounts if mount)
    importers = {node.file_path: node for node in files if (node.metadata or {}).get("imports") and is_ts(node)}
    if not importers:
        return
    imports: dict[str, list[tuple[str, _Import]]] = {}
    for path, node in importers.items():
        mount = next((prefix for prefix in prefixes if path.startswith(prefix)), "")
        records: list[_Import] = (node.metadata or {})["imports"]
        imports[path] = [(mount + target, item) for item in records if (target := _leads_to(item))]
    exports = _Exports(graph, imports)
    take_whole = cache(exports.every)
    for path, notes in imports.items():
        owner = importers[path].id
        for target, item in notes:
            if (default := exports.default.get(target)) and _takes_the_default(item):
                yield owner, default
            if item.get("whole"):
                yield from ((owner, symbol) for symbol in take_whole(target))
            if not item.get("type_only"):
                for spec in item.get("specifiers", ()):
                    if not spec.get("type_only") and (symbol := _find_symbol_in_file(spec["name"], target, graph)) is not None:
                        yield owner, symbol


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


_OF_SETTINGS, _FOLDERS = frozenset({"package", "places", "sources"}), frozenset({"folders"})  # `ModuleResolver.of_settings`


def _asks_otherwise(node: Node, modules: ModuleResolver, questions: Set[str]) -> bool:
    """Whether one of these questions that the file asked beside its imports has another answer now."""
    asked, path = (node.metadata or {}).get(ASKED_OF_SETTINGS, ()), node.file_path.removeprefix("frontend/")
    return any(modules.of_settings(question, text, path) != answer for question, text, answer in asked if question in questions)


def _reads_otherwise(node: Node, modules: ModuleResolver) -> bool:
    """Whether an import of the file leads elsewhere than the graph says, another text of it means something else, or the file belongs to
    another package."""
    notes, path = node.metadata or {}, node.file_path.removeprefix("frontend/")
    package = modules.package_around(path)
    if notes.get(INSIDE) != (path.removeprefix(f"{package}/") if package else None):
        return True
    if _asks_otherwise(node, modules, _OF_SETTINGS):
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
    seen: dict[str, Edge] = {}
    source = f"{node.file_path}:{Path(node.file_path).name}:File"
    looked_up: list[_Import] = []
    for before in imports:
        parsed = before.copy()
        parsed.pop("leads_to", None)  # of the last time, where the file was not parsed since
        parsed.pop("outside", None)
        parsed.pop("named", None)
        looked_up.append({**parsed, **_look_up(parsed, node.file_path.removeprefix("frontend/"), modules)})
    for item in looked_up:
        if "leads_to" not in item:
            continue
        path, how, *guess = item["leads_to"]
        target = f"frontend/{path}"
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


def _takes_the_default(item: _Import) -> bool:
    """Whether an import may use what the module exports as its default. The importer calls it as it likes, so no name says it:
    ``import Home from './x'``, ``export { default } from './x'``, ``import * as x``, and ``import('./x')``, which gives the whole module."""
    specifiers = item.get("specifiers", [])
    whole = item.get("loaded_by") == "import" or (not specifiers and "loaded_by" in item)
    return whole or any(spec.get("default") or spec["name"] == "default" or spec["name"].startswith("* as ") for spec in specifiers)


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


def _leads_to(item: _Import) -> str:
    return item["leads_to"][0] if "leads_to" in item else ""


def imports_that_move(graph: KnowledgeGraph, now: KnowledgeGraph, frontend_root: Path) -> tuple[set[str], set[str]]:
    """The files of the stored *graph* that have an import which leads elsewhere among the files of *now*, by the project
    settings of today, or that belong to another package. A file that comes or goes can do that to any import: it is its
    target, wins over its target, or makes the answer ambiguous; so can a ``package.json`` or a ``tsconfig.json``. No source
    is opened: the graph keeps what a file imports, and where that led.

    And those for which only the folders near them are others: what they show to who imports them stays."""
    modules = module_resolver(now, frontend_root)
    moved = {node.file_path for node in frontend_files(graph, None) if _reads_otherwise(node, modules)}
    return moved, {node.file_path for node in frontend_files(graph, None) if _asks_otherwise(node, modules, _FOLDERS)} - moved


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
