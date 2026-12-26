"""Read the liveness of already resolved TypeScript imports from the graph."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from functools import cache
from typing import TYPE_CHECKING, NotRequired, TypedDict

from code_intel.constants import NodeKind
from pipeline.ts_file_walker import is_ts

if TYPE_CHECKING:
    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Node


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


def _takes_the_default(item: _Import) -> bool:
    """Whether an import may use what the module exports as its default. The importer calls it as it likes, so no name says it:
    ``import Home from './x'``, ``export { default } from './x'``, ``import * as x``, and ``import('./x')``, which gives the whole module."""
    specifiers = item.get("specifiers", [])
    whole = item.get("loaded_by") == "import" or (not specifiers and "loaded_by" in item)
    return whole or any(spec.get("default") or spec["name"] == "default" or spec["name"].startswith("* as ") for spec in specifiers)


def _leads_to(item: _Import) -> str:
    return item["leads_to"][0] if "leads_to" in item else ""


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
