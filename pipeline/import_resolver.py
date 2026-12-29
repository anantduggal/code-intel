"""Resolve Python imports into IMPORTS edges with confidence scoring.

Pipeline stage: takes a KnowledgeGraph with File + symbol nodes and a SymbolTable,
resolves import statements to target nodes, and creates IMPORTS edges with
ExternalModule placeholder nodes for third-party/stdlib imports.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import sys
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, add_places
from code_intel.models import Edge, Node
from pipeline import repo_files
from pipeline.languages.of_file import is_python
from pipeline.module_scope import ModuleScope, read_module_scope
from pipeline.package_names import ProjectFolders
from pipeline.parse_cache import cached_parse
from pipeline.py_imports import OWN_IMPORTS, ImportChoice, PyImport, import_bindings, records
from pipeline.py_variables import variable_id
from pipeline.scan import leads_out
from pipeline.source import read_source, written_at
from pipeline.symbol_table import SymbolTable

logger = logging.getLogger(__name__)

#: In a file's digest by name (``KnowledgeGraph.import_digests``): its star imports, which bind names that nobody lists.
STAR = "*"

PY_LANGUAGE = Language(tree_sitter_python.language())
_MODULE_PARSER = Parser(PY_LANGUAGE)

# Type alias for pre-computed re-export map: {module_path: {exported_name: resolved_qualified_name}}
ReExportMap = dict[str, dict[str, str]]


@dataclass
class _ReExports:
    """The names packages re-export, and per package the ``__init__.py`` files a lookup in it reads: its own and those
    of the packages it imports from, transitively (a hop that resolves nothing was still read). ``read`` gathers what
    the lookups since the last ``take`` read, and the modules ``_module_binding`` followed: the import sources of the
    file being resolved. ``held``: the files git holds, None without such a list. What a module binds, and what lies beside
    a package, is looked up once: a large project asks for thousands of names of one package."""

    names: ReExportMap
    reads: dict[str, frozenset[str]]
    repo_path: Path
    held: frozenset[str] | None = None
    read: set[str] = field(default_factory=set)
    _scopes: dict[str, ModuleScope | None] = field(default_factory=dict)
    _beside: dict[str, frozenset[str] | None] = field(default_factory=dict)

    def scope(self, module_file: str) -> ModuleScope | None:
        if module_file not in self._scopes:
            self._scopes[module_file] = read_module_scope(self.repo_path / module_file)
        return self._scopes[module_file]

    def beside(self, package_file: str) -> frozenset[str] | None:
        """What lies in the folder of an ``__init__.py``, each up to its first dot; None where nobody can say."""
        if package_file not in self._beside:
            try:
                self._beside[package_file] = frozenset(p.name.partition(".")[0] for p in (self.repo_path / package_file).parent.iterdir())
            except OSError:
                self._beside[package_file] = None
        return self._beside[package_file]

    def lookup(self, module: str, name: str) -> str | None:
        self.read |= self.reads.get(module, frozenset())
        return self.names.get(module, {}).get(name)

    def take(self) -> set[str]:
        read, self.read = self.read, set()
        return read


@dataclass
class RawImport:
    """A single import extracted from a Python file."""

    source_file: str  # file path of the importing file
    module_path: str  # dotted module path (e.g., "shop_app.os.clients.example.memory")
    imported_names: list[tuple[str, str | None]]  # (name, alias) pairs; alias is None if no alias
    import_style: str  # "import", "from_import", or "relative"
    is_relative: bool  # True if starts with dots
    dot_count: int  # Number of leading dots (0 for absolute)
    is_star: bool  # True if "from X import *"
    line: int  # Source line number
    deferred: bool = False  # True if inside a function/class body (bound only when it runs)
    branch: bool = False  # True at module scope inside an ``if``, ``try``, ... (see _ImportChoices)
    at: list[int] | None = None  # where the module is written: [line, column]
    names_at: dict[tuple[str, str | None], list[list[int]]] = field(default_factory=dict)  # and each place of ``imported_names``

    def places(self, name: str = "", alias: str | None = None) -> list[list[int]]:
        """Where the import names *name*, or the module."""
        return self.names_at.get((name, alias)) or [self.at or [self.line]]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def resolve_imports(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    repo_path: Path,
    changed_files: set[str] | None = None,
    files: Iterable[str] | None = None,
) -> KnowledgeGraph:
    """Resolve imports across all Python files and add IMPORTS edges.

    Two-pass architecture:
    1. Build file index + root package set, extract raw imports from all files
    2. Resolve each import to a target node, create IMPORTS edges

    Args:
        graph: KnowledgeGraph with File/Folder + symbol nodes from Phases 2-3.
        symbol_table: SymbolTable mapping qualified_name -> Node from Phase 3.
        repo_path: Absolute path to the repository root.
        files: What git holds of the repository, the build's list: a stub is read only when it is on it. None: no list.

    Returns:
        The same KnowledgeGraph enriched with IMPORTS edges and ExternalModule nodes.
    """
    # Pass 1: build indexes
    modules = ModuleFiles(graph, repo_path)
    suffix_index = _build_suffix_index(modules.files, _first_paths(graph))

    # Pass 1a: build re-export map
    reexport_map = _build_reexport_map(modules, symbol_table, repo_path)
    logger.info(
        "ReExportMap: %d packages with %d total re-exports",
        len(reexport_map),
        sum(len(v) for v in reexport_map.values()),
    )
    reexports = _ReExports(reexport_map, _package_reads(modules, repo_path), repo_path, None if files is None else frozenset(files))

    # Pass 1b: extract raw imports from all files
    # Prefer pre-cached metadata from parser (no file re-read); fall back to disk
    all_imports: list[RawImport] = []
    # file -> the files its imports were looked up in and followed through, and the folders of which it matters whether they are packages
    sources: dict[str, set[str]] = {}
    cache_hits = 0
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not is_python(node):
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        if node.metadata:
            for key in ("unbound_imports", "import_choices", "imported_twice", OWN_IMPORTS):  # this resolution finds them again
                node.metadata.pop(key, None)
        sources[node.file_path] = set()
        cache_hits += bool(node.metadata and "py_imports" in node.metadata)
        all_imports.extend(_imports_of(node, repo_path))
    logger.info(
        "Import extraction: %d files from metadata cache, %d from disk, %d total imports",
        cache_hits, len(all_imports) - cache_hits, len(all_imports),
    )

    # Pass 2: resolve each import. Module-scope imports first; a deferred
    # (function/class-local) import adds an edge only where module scope has none
    # binding the same name, and its edges are marked ``deferred``. A local
    # ``from m import Cart as _C`` next to a module-level ``from m import Cart`` binds
    # ``_C``: its edge stays (storage keeps one edge per pair; the tracer reads both).
    external_modules: dict[str, Node] = {}
    module_scope_pairs: dict[tuple[str, str, str | None], Edge] = {}

    def leads_of(imp: RawImport) -> Iterator[_Lead]:
        """What an import leads to, in each module that it may be."""
        options, certain = modules.options(imp.source_file, imp.dot_count, imp.module_path, _only_name(imp))
        for nth, module in enumerate(options):
            here = module in modules.files or not imp.is_star
            found = _resolve_import(
                imp, module, modules, suffix_index, symbol_table, external_modules, graph, repo_path, reexports) if here else []
            if not certain and module != imp.module_path:  # a file that has none of the names is not the one
                found = [
                    replace(edge, confidence=min(edge.confidence, MAY_RUN)) for edge in found if "name_without_node" not in edge.metadata
                ]
            yield _Lead(imp if nth == 0 else replace(imp, branch=True), found, modules.files.get(module), certain)

    by_stars: _ByStars = defaultdict(dict)

    def of_another(node: Node) -> list[_Lead]:
        """What the imports of a file lead to that is not resolved now."""
        read, reexports.read = reexports.read, set()  # this is no reading of the file that asks
        own = sorted(_imports_of(node, repo_path), key=lambda i: i.deferred)
        in_order = _with_star_names(own, modules, repo_path, by_stars)
        found = [
            lead
            for each in in_order
            for imp in modules.name_by_name(each)
            if imp.imported_names or not imp.is_star
            for lead in leads_of(imp)
        ]
        reexports.read = read
        return found

    choices = _ImportChoices(graph, sources, of_another, by_stars)
    # file -> all that a reader of its imports can see, by the name that he sees it by
    bound: dict[str, dict[str, list[str]]] = {path: defaultdict(list) for path in sources}
    ways: dict[tuple[str, str], list[dict[str, object]]] = {}  # (file, target) -> how the file imports it
    in_order = _with_star_names(sorted(all_imports, key=lambda i: i.deferred), modules, repo_path, by_stars)
    for imp in (single for each in in_order for single in modules.name_by_name(each)):
        if imp.is_star:
            found_in = modules.find(imp.source_file, imp.dot_count, imp.module_path)
            bound[imp.source_file][STAR].append(repr((imp.dot_count, imp.module_path, found_in)))  # what a reader's lookup follows
        if imp.is_star and not imp.imported_names:
            continue
        edges = []
        for lead in leads_of(imp):
            choices.add(lead)
            edges += lead.edges
        sources[imp.source_file] |= reexports.take() | modules.deciding(imp.source_file, imp.dot_count, imp.module_path)
        if imp.is_star:  # the names it binds are looked up when one is used (``_ClassResolver.star_member``)
            continue
        for edge in edges:
            edge.metadata.setdefault("call_at", imp.places()[0])
            if edge.metadata.pop("unbound", False):
                _record_unbound(graph, edge, imp)
            if imp.dot_count > 1:
                edge.metadata["dots"] = imp.dot_count  # ``from ..m import x`` is another module than ``from .m import x``
            pair = (edge.source_id, edge.target_id, edge.metadata.get("alias"))
            if imp.deferred:
                if (kept := module_scope_pairs.get(pair)) is not None:  # no link of its own, but a place of that one
                    add_places(kept, edge)
                    continue
                edge.metadata["deferred"] = True
            else:
                module_scope_pairs.setdefault(pair, edge)
            graph.add_edge(edge)
            leads = {key: value for key, value in edge.metadata.items() if key not in ("call_at", "places")}  # where it leads, not where it stands
            named = edge.metadata.get("name_without_node")
            told = [repr((edge.target_id, edge.confidence, sorted(leads.items())))]
            if named and graph.get_node(variable_id(edge.target_id.rsplit(":", 2)[0], named)) is not None:
                told.append(named)  # no link leads to a variable, but who reads this import finds it
            names = {name.partition(".")[0] for name, _ in import_bindings(edge, choices.files)}
            for name in names or {edge.metadata.get("alias") or named or imp.module_path.partition(".")[0]}:
                bound[imp.source_file][name] += told
            way = {key: value for key, value in leads.items() if key != "name_without_node"}
            if "name_without_node" not in edge.metadata and way not in (known := ways.setdefault(pair[:2], [])):
                known.append(way)
    for path, several in choices.record().items():
        for name, found in several.items():
            bound[path][name].append(repr(found))
    for (file_id, target), known in ways.items():
        file_node = graph.get_node(file_id)
        if len(known) > 1 and file_node is not None:  # storage keeps one edge per (file, target)
            file_node.metadata = file_node.metadata or {}
            file_node.metadata.setdefault("imported_twice", []).extend([target, way] for way in known)
    for path, own in choices.record_own().items():  # without their lines: a line more above them changes nothing for a reader
        for _, name, *rest in own:
            bound[path][name.partition(".")[0]].append(repr((name, rest)))
    for path, read in sources.items():
        read.update(*by_stars.get(path, {}).values())
    _keep_import_sources(graph, sources)
    for path, seen in bound.items():
        graph.set_import_digest(path, {name: hashlib.sha256("\n".join(sorted(told)).encode()).hexdigest()[:16] for name, told in sorted(seen.items())})

    return graph


def _with_star_names(imports: list[RawImport], modules: ModuleFiles, repo_path: Path, by_stars: _ByStars) -> Iterator[RawImport]:
    """The imports, a star import at module scope with the names it binds, so that it is a choice for each like a named
    import. One whose module cannot be read may bind any name that another star import of the file does. Where every
    import on the way runs there is no choice: the names are looked up when one is used."""
    star_names = _StarNames(modules, repo_path)
    stars: dict[str, list[tuple[RawImport, _Given]]] = {}
    unsure: set[str] = set()  # the files in which one of them may not bind what its text says
    for imp in imports:
        if imp.is_star and not imp.deferred:
            given = star_names.of(module := modules.find(imp.source_file, imp.dot_count, imp.module_path))
            if module is not None:
                by_stars[imp.source_file][module] = given.read
            _, certain = modules.options(imp.source_file, imp.dot_count, imp.module_path)
            if imp.branch or given.branched or not given.all_known or not certain:
                unsure.add(imp.source_file)
            stars.setdefault(imp.source_file, []).append((imp, given))
    named: dict[int, list[RawImport]] = {}
    for path, found in stars.items():
        if path not in unsure:
            continue
        scope = read_module_scope(repo_path / path)
        every = {name for _, given in found for name in given.names} - (scope.names if scope is not None else set())
        for imp, given in found:
            known = [(name, None) for name in sorted(every & given.names)]
            maybe = [] if given.all_known else [(name, None) for name in sorted(every - given.names)]
            named[id(imp)] = [replace(imp, imported_names=known), replace(imp, imported_names=maybe, branch=True)]
    for imp in imports:
        yield from named.get(id(imp), [imp])


@dataclass(frozen=True)
class _Given:
    """What ``from module import *`` binds: the names, whether these are all, the modules read to know it, and whether an
    import in one of them may not run."""

    names: frozenset[str] = frozenset()
    all_known: bool = False
    read: frozenset[str] = frozenset()
    branched: bool = False


class _StarNames:
    """The names each module gives to a star import, its own star imports followed. Worked out once per module."""

    def __init__(self, modules: ModuleFiles, repo_path: Path) -> None:
        self._modules = modules
        self._repo_path = repo_path
        self._given: dict[str, _Given] = {}

    def of(self, module_file: str | None) -> _Given:
        if module_file is None:
            return _Given()
        scopes: dict[str, ModuleScope | None] = {}
        stars: dict[str, list[str | None]] = {}
        todo = [module_file]
        while todo:
            here = todo.pop()
            if here in scopes or here in self._given:
                continue
            scope = scopes[here] = read_module_scope(self._repo_path / here)
            follow = scope.stars if scope is not None else ()
            stars[here] = [self._modules.find(here, dots, module) for dots, module in follow]
            todo.extend(m for m in stars[here] if m is not None)
        # Modules may take names from each other in a circle: until nothing is added. The last found goes first, so a
        # chain takes one round.
        moved = bool(scopes)
        while moved:
            moved = False
            for here in reversed(scopes):
                given = self._one(here, scopes[here], stars[here])
                moved = moved or given != self._given.get(here)
                self._given[here] = given
        return self._given[module_file]

    def _one(self, here: str, scope: ModuleScope | None, stars: list[str | None]) -> _Given:
        if scope is None:
            return _Given(read=frozenset({here}))
        taken = [self._given.get(m, _Given(all_known=True)) if m is not None else _Given() for m in stars]
        names = scope.given.union(*(t.names for t in taken))
        read = frozenset({here}).union(*(t.read for t in taken))
        branched = scope.branched or any(t.branched for t in taken)
        all_known = scope.listed is not None or all(t.all_known for t in taken)
        return _Given(frozenset(n for n in names if scope.gives(n)), all_known, read, branched)


class _Lead(NamedTuple):
    """An import, the edges it resolved to in one module that it may be, the file of that module, and whether it is certain that it is this one."""

    imp: RawImport
    edges: list[Edge]
    module_file: str | None
    certain: bool


#: File -> each module that it has a star import of -> that and all those that give it names by star imports of their own.
_ByStars = dict[str, dict[str, frozenset[str]]]
#: What an import binds a name to, and the (file, name) it takes there when that is in the repository.
_Taken = tuple[ImportChoice, tuple[str, str] | None]


class _ImportChoices:
    """What a module-level name may be when imports in branches bind it too (``try`` / ``except ImportError``, ``if`` /
    ``else``). Which of them runs last is not told by the source, so none is picked: each is a choice. An import outside
    any branch settles the name again, but one of a name that has choices in its own module takes them all. A name that is
    only possibly from a file has choices too, if only one.

    What is noted of a file is the same whichever files are resolved with it (the keys of *read*): of the imports of all others that a name is
    followed into, *of_another* says where they lead. *read* gets, for each file, those that its names are followed through, and those that one
    of these has a star import of (*by_stars*), which can give the name after an edit: else nobody behind them is asked about it."""

    def __init__(
        self, graph: KnowledgeGraph, read: dict[str, set[str]], of_another: Callable[[Node], list[_Lead]], by_stars: _ByStars
    ) -> None:
        self._graph, self._here, self._read, self._of_another, self._by_stars = graph, read.keys(), read, of_another, by_stars
        self._looked_into = set(read)
        self.files = {n.file_path: n.id for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
        # (file, name) -> each import at module scope that may bind it, with the (file, name) it takes when that is in the repository
        self._bound: dict[tuple[str, str], list[_Taken]] = {}
        self._unsure: set[tuple[str, str]] = set()
        # file -> each import in a function or a class body: the name, what it binds, whether it is certain, and whether it stands in a branch
        self._deferred: dict[str, list[tuple[str, _Taken, bool, bool]]] = {}
        # (file, name) -> what the module hands on under the name, in source order, and whether one of it is only possibly the module
        self._handed_on: dict[tuple[str, str], tuple[list[_Taken], bool]] = {}
        # file -> (line, name) of each import in a function or a class body, what it binds, and whether it is certain
        self._late: dict[str, list[tuple[int, str, ImportChoice, tuple[str, str] | None, bool]]] = {}

    def add(self, lead: _Lead) -> None:
        """Take in one import of a file, in source order."""
        imp, edges, module_file, certain = lead
        targets = {name: target for edge in edges for name, target in import_bindings(edge, self.files)}
        if imp.deferred and imp.import_style == "import":  # ``import shop.a`` binds ``shop``, and ``shop.a`` is known by it
            for name in {imp.module_path.split(".", 1)[0]: None, **targets} if not imp.imported_names else ():
                choice = ImportChoice(target=targets.get(name), module=imp.module_path)
                self._late.setdefault(imp.source_file, []).append((imp.line, name, choice, None, certain))
        for name, alias in imp.imported_names or [(imp.module_path.split(".", 1)[0], None)]:
            target = targets.get(alias or name)
            choice = ImportChoice(target=target, module="." * imp.dot_count + imp.module_path)
            own = imp.import_style == "import" or module_file is None or (target or "").startswith(f"{module_file}:")
            taken = None if own or module_file is None else (module_file, name)
            key = (imp.source_file, alias or name)
            if imp.deferred and (imp.imported_names or imp.import_style != "import"):
                self._late.setdefault(imp.source_file, []).append((imp.line, alias or name, choice, taken, certain))
            if imp.deferred:
                self._deferred.setdefault(imp.source_file, []).append((alias or name, (choice, taken), certain, imp.branch))
                continue
            found = self._bound.setdefault(key, [])
            if not imp.branch:
                found.clear()
                self._unsure.discard(key)
            if not certain:
                self._unsure.add(key)
            found.append((choice, taken))

    def record(self) -> dict[str, dict[str, list[ImportChoice]]]:
        """Keep on each File the names with several choices, and return them by file."""
        several: dict[str, dict[str, list[ImportChoice]]] = {}
        in_functions = ((path, each[0]) for path in self._here for each in self._deferred.get(path, ()))
        here = [*dict.fromkeys([*self._bound, *in_functions])]
        self._settle(here)
        for path, name in here:
            bound, unsure = self._last((path, name))
            followed = [self._followed(*taken, self._read[path]) for taken in bound]
            distinct = {choice["target"] or choice["module"]: choice for found, _ in reversed(followed) for choice in reversed(found)}
            if len(distinct) > 1 or unsure or any(maybe for _, maybe in followed):
                several.setdefault(path, {})[name] = list(reversed(distinct.values()))
        for path, names in several.items():
            node = self._graph.get_node(self.files.get(path, ""))
            if node is not None:
                node.metadata = {**(node.metadata or {}), "import_choices": names}
        return several

    def record_own(self) -> dict[str, list[Any]]:
        """Keep on each File what the imports in its functions and class bodies bind (``OWN_IMPORTS``), and return it by file: [line, name,
        all that the name may be, whether it is that for certain]."""
        own: dict[str, list[Any]] = {}
        for path in [path for path in self._here if path in self._late]:
            for line, name, choice, taken, certain in self._late[path]:
                found, unsure = self._followed(choice, taken, self._read[path])
                is_open = unsure or len(found) > 1
                own.setdefault(path, []).append([line, name, found if is_open else [choice], certain and not is_open])
            node = self._graph.get_node(self.files.get(path, ""))
            if node is not None:
                node.metadata = {**(node.metadata or {}), OWN_IMPORTS: own[path]}
        return own

    def _open(self, choice: ImportChoice, taken: tuple[str, str] | None) -> bool:
        found, unsure = self._followed(choice, taken, set())
        return unsure or len(found) > 1

    def _followed(self, choice: ImportChoice, taken: tuple[str, str] | None, through: set[str]) -> tuple[list[ImportChoice], bool]:
        """What an import of ``taken`` may bind, followed from module to module, each looked at once; and whether one on the
        way is only possibly the module. *through* gets the files on the way."""
        found: dict[str, ImportChoice] = {}
        unsure = False
        todo, seen = [(choice["target"], taken)], {taken: None}
        while todo:
            target, key = todo.pop()
            further, maybe = self._last(key) if key is not None else ([], False)
            unsure = unsure or maybe
            if not further:
                found.setdefault(target or choice["module"], ImportChoice(target=target, module=choice["module"]))
            for there, after in reversed(further):
                if after is None or after not in seen:
                    seen[after] = None
                    todo.append((there["target"] or (target if len(further) == 1 else None), after))
        by_stars = set[str]()
        for path in (key[0] for key in seen if key is not None):
            through.add(path)
            for module, read in self._by_stars.get(path, {}).items():
                if module not in by_stars:  # else all behind it came with it
                    by_stars |= read
        through |= by_stars
        return list(found.values()) or [choice], unsure

    def _last(self, key: tuple[str, str]) -> tuple[list[_Taken], bool]:
        """What a module hands on under a name, the last in the source first, and whether one of it is only possibly the module."""
        handed_on, unsure = self._handed_on[key]
        return handed_on[::-1], unsure

    def _settle(self, todo: list[tuple[str, str]]) -> None:
        """Find out what is handed on under these names, and under all those that they can lead to. What a function imports counts if it can be
        several things, and that depends on what the others hand on. So those of all of them are gone through file by file, as a whole build does it: each
        sees what the functions of the files before it import, and of the files after it only what stands outside of functions."""
        todo = [*todo]
        while todo:
            if (one := todo.pop()) in self._handed_on:
                continue
            path, name = one
            if path not in self._looked_into:
                self._looked_into.add(path)
                if (node := self._graph.get_node(self.files.get(path, ""))) is not None:
                    for lead in self._of_another(node):
                        self.add(lead)
            self._handed_on[one] = self._bound.get(one, []), one in self._unsure
            late = (taken for each, taken, _, _ in self._deferred.get(path, ()) if each == name)
            todo += [after for _, after in (*self._bound.get(one, ()), *late) if after is not None]
        for path in sorted({path for path, _ in self._handed_on}):
            for name, taken, certain, branch in self._deferred.get(path, ()):
                if (one := (path, name)) not in self._handed_on:
                    continue
                found, unsure = self._handed_on[one]
                if (found and not unsure) or (certain and not self._open(*taken)):
                    continue  # the module's own import of the name is the one, or the edge says it all
                self._handed_on[one] = [*(found if branch else ()), taken], (unsure and branch) or not certain


def _record_unbound(graph: KnowledgeGraph, edge: Edge, imp: RawImport) -> None:
    """Note on the importing File that the module's source does not bind the imported name: running the import raises
    ImportError, unless another module sets the name as an attribute (astropy's py3compat sets ``util.u``). On the File,
    not the edge: storage keeps one edge per (file, module), so the edge of ``from .core import io, any`` is ``io``'s."""
    file_node = graph.get_node(edge.source_id)
    if file_node is None:
        return
    entry = {"line": imp.line, "module": "." * imp.dot_count + imp.module_path, "name": edge.metadata["name_without_node"]}
    if file_node.metadata is None:
        file_node.metadata = {}
    file_node.metadata.setdefault("unbound_imports", []).append(entry)


def _keep_import_sources(graph: KnowledgeGraph, sources: dict[str, set[str]]) -> None:
    """Record each resolved file's import sources: an incremental build re-resolves the file when one changes."""
    for path, read in sources.items():
        graph.set_import_sources(path, read)


# ---------------------------------------------------------------------------
# Index builders
# ---------------------------------------------------------------------------


def _build_file_index(graph: KnowledgeGraph) -> dict[str, str]:
    """Build module_path -> file_path index from File nodes.

    'shop_app.os.clients.example.memory' -> 'shop_app/os/clients/example/memory.py'
    'core.knowledge' -> 'core/knowledge/__init__.py'
    """
    index: dict[str, str] = {}
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.file_path.endswith(".py"):
            continue
        module_path = _file_to_module(node.file_path)
        # Package __init__.py takes precedence over sibling module with same name
        if module_path not in index or node.file_path.endswith("__init__.py"):
            index[module_path] = node.file_path
    return index


def _first_paths(graph: KnowledgeGraph) -> dict[str, str]:
    """Each module's smallest file path: where a full build first walks it (``a.py`` before ``a/__init__.py``)."""
    first: dict[str, str] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and node.file_path.endswith(".py"):
            module_path = _file_to_module(node.file_path)
            first[module_path] = min(first.get(module_path, node.file_path), node.file_path)
    return first


def _build_suffix_index(file_index: dict[str, str], first_paths: dict[str, str]) -> dict[str, list[str]]:
    """Build base_name -> [full_module_path, ...] for suffix matching.

    Enables resolving bare imports like 'import utils' when multiple
    files named utils.py exist at different paths.
    """
    suffix_idx: dict[str, list[str]] = {}
    for module_path in file_index:
        base = module_path.rsplit(".", 1)[-1]
        suffix_idx.setdefault(base, []).append(module_path)
    # Candidates in the order a full build walks them in (git ls-files: by each module's first path), whatever order
    # the graph holds its files in: a refresh re-adds the files it re-parses last, and _resolve_suffix breaks distance
    # ties by position.
    for candidates in suffix_idx.values():
        candidates.sort(key=first_paths.__getitem__)
    return suffix_idx


def _build_root_packages(graph: KnowledgeGraph) -> set[str]:
    """Build set of root-level package names that exist in the repo."""
    roots: set[str] = set()
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FOLDER:
            parts = node.file_path.split("/")
            if len(parts) == 1:
                roots.add(parts[0])
    # Also add top-level Python files as root modules
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and "/" not in node.file_path and node.file_path.endswith(".py"):
            roots.add(node.file_path.removesuffix(".py"))
    return roots


def _on_own_path(module: str, importing_file: str, file_index: dict[str, str]) -> str | None:
    """The module as the index names it, when it stands in the folder that Python looks in for ``importing_file``'s own
    imports: the folder of a script, or the one that holds the outermost package the file is in. None when it does not, or
    when Python's own library has the name too: which of the two it is depends on how the program is started."""
    folder = importing_file.rpartition("/")[0].replace("/", ".")
    while folder and file_index.get(folder, "").endswith("/__init__.py"):
        folder = folder.rpartition(".")[0]
    root = module.split(".")[0]
    found = folder and f"{folder}.{root}" in file_index and root not in sys.stdlib_module_names
    return f"{folder}.{module}" if found else None


def _python_folders(file_index: dict[str, str]) -> dict[str, str]:
    """Each folder with Python code in it or below: its name as a module -> its path."""
    found: dict[str, str] = {}
    for path in file_index.values():
        folder = path.rpartition("/")[0]
        while folder and (name := folder.replace("/", ".")) not in found:
            found[name] = folder
            folder = folder.rpartition("/")[0]
    return found


def _package_holders(file_index: dict[str, str]) -> dict[str, list[str]]:
    """Each package or module below the top of the repository that stands in no package -> the folders that hold one of
    that name. A folder without ``__init__.py`` is a package too, a namespace."""
    found: dict[str, dict[str, None]] = {}
    for path in sorted(file_index.values()):
        parts = path.removesuffix(".py").split("/")
        for n in range(1, len(parts)):
            folder = ".".join(parts[:n])
            if file_index.get(folder, "").endswith("/__init__.py"):
                break
            found.setdefault(parts[n], {})[folder] = None
    return {top: list(folders) for top, folders in found.items()}


def _only_name(imp: RawImport) -> str:
    """What a ``from`` import of one name takes; "" for any other import."""
    return imp.imported_names[0][0] if imp.import_style != "import" and len(imp.imported_names) == 1 else ""


def _packages_that_decide(module: str, importing_file: str, file_index: dict[str, str], elsewhere: list[str]) -> set[str]:
    """The folders around ``importing_file`` whose being a package or not decides whether it imports a module that stands
    in one of them (``_on_own_path``) or the one ``elsewhere``."""
    root = module.split(".")[0]
    folders = importing_file.split("/")[:-1]
    around = [".".join(folders[:n]) for n in range(len(folders), 0, -1)]
    holding = [n for n, folder in enumerate(around) if f"{folder}.{root}" in file_index and f"{folder}.{module}" not in elsewhere]
    if not holding or root in sys.stdlib_module_names:
        return set()
    return {folder.replace(".", "/") for folder in around[: holding[-1] + 1]}


class ModuleFiles:
    """Which module, and which repository file, ``from <dots><module> import ...`` in a file reads."""

    def __init__(self, graph: KnowledgeGraph, repo_path: Path) -> None:
        self.files = _build_file_index(graph)
        self.roots = _build_root_packages(graph)
        self._projects = ProjectFolders(repo_path)
        self._folders = _python_folders(self.files)
        self._holders = _package_holders(self.files)
        self._repo_path = repo_path
        self._graph = graph
        files = (n for n in graph.iter_nodes() if n.kind == NodeKind.FILE)
        self.with_stars = {n.file_path for n in files if any(rec.get("is_star") for rec in (n.metadata or {}).get("py_imports") or ())}
        self.is_a_package = functools.cache(self._names_as_a_package)

    def may_be_taken_over(self, node: Node) -> bool:
        """Whether a star import stands after a constant of its module: it may bind the name to something else."""
        if node.kind != NodeKind.CONSTANT or node.file_path not in self.with_stars:
            return False
        scope = read_module_scope(self._repo_path / node.file_path)
        return scope is not None and node.name in scope.after

    def options(self, importing_file: str, dots: int, module: str, name: str = "") -> tuple[list[str], bool]:
        """Each module it may be, as the file index names it, and whether it is certain that it is this one. When it may
        be one of a library, ``module`` itself is among them. A package that is only folders may lie in several projects
        (PEP 420): with *name*, what is imported from it, it is the folder that has the name."""
        if dots:
            return [_resolve_relative_import(importing_file, dots, module or None)], True
        own = _on_own_path(module, importing_file, self.files)
        if own and not self._within_a_root(own, module, importing_file):
            return [own], True
        return self._installed(module, importing_file, name)

    def beside(self, importing_file: str, module: str) -> str | None:
        """The file that has the name of the absolute *module* in the importing file's own folder."""
        folder = importing_file.rpartition("/")[0].replace("/", ".")
        return self.files.get(f"{folder}.{module}") if folder else None

    @functools.cached_property
    def _imports(self) -> list[tuple[str, PyImport]]:
        return [(path, rec) for path, found in self.imports_of.items() for rec in found]

    @functools.cached_property
    def imports_of(self) -> dict[str, list[PyImport]]:
        return {n.file_path: found for n in self._graph.iter_nodes() if n.kind == NodeKind.FILE and (found := records(n))}

    def takes_through(self, folder: str, path: str) -> bool:
        """The file at *path* has the *folder* in the name of what it takes, or takes something relative to it."""
        return any(self._goes_through(folder, path, rec) for rec in self.imports_of.get(path, ()))

    def _names_as_a_package(self, folder: str) -> bool:
        """Some import of the project has the *folder* (``src``, ``services.api``) in the name of what it takes, or is relative to it."""
        return any(self._goes_through(folder, path, rec) for path, rec in self._imports)

    def _goes_through(self, folder: str, importing_file: str, rec: PyImport) -> bool:
        """What it takes stands in the *folder*: ``import click`` in ``examples/click/app.py`` has only the word."""
        module = rec.get("module_path", "")
        names = [module, *(f"{module}.{n[0]}".lstrip(".") for n in rec.get("names", ()))]
        if dots := rec.get("dot_count", 0):
            around = ".".join(importing_file.split("/")[:-dots])  # the package that the dots stand for
            inside = [f"{around}.{name}" for name in names] if f"{folder}.".startswith(f"{around}.") else []
            return any(name.startswith(f"{folder}.") for name in inside)
        parts = folder.split(".")
        ends = [f"{'.'.join(parts[n:])}." for n in range(len(parts))]  # any folder above it can be the one that Python looks in
        inside = [f"{folder}.{name.removeprefix(end).partition('.')[0]}" for name in names for end in ends if name.startswith(end)]
        return any(name in self.files or name in self._folders for name in inside)

    def name_by_name(self, imp: RawImport) -> list[RawImport]:
        """The import as it is; of names from a package that is only folders, one import for each: they may lie in different
        ones."""
        if imp.dot_count or imp.is_star or imp.import_style == "import" or len(imp.imported_names) < 2:
            return [imp]
        module = self.options(imp.source_file, 0, imp.module_path)[0][0]
        split = module in self._folders and module not in self.files
        return [replace(imp, imported_names=[one]) for one in imp.imported_names] if split else [imp]

    def _within_a_root(self, own: str, module: str, importing_file: str) -> bool:
        """The file is in a package, and the folder above that package (where ``own`` is) is itself only a part of a name: it
        lies below a folder that a project is installed from. Python looks in that one, never here."""
        folder = self._folders[own.removesuffix(f".{module}")]
        return folder != importing_file.rpartition("/")[0] and self._part_of_a_name(folder)

    def _part_of_a_name(self, folder: str) -> bool:
        """A folder that a project sets apart to be installed from (``ProjectFolders.sets_apart``) lies above this one."""
        parts = folder.split("/")
        return any(self._projects.sets_apart("/".join(parts[:n]), parts[n]) for n in range(1, len(parts)))

    def _sure(self, top: str) -> list[str]:
        """The folders holding ``top`` that Python surely searches: the top of the repository, and those that a project is
        installed from."""
        held = [h for h in self._holders.get(top, []) if self._projects.installs(self._folders[h], top)]
        return ["", *held] if top in self._folders else held

    def _loose(self, top: str) -> list[str]:
        """The other folders holding ``top``. Any may be searched too, but not one that is itself a part of a name."""
        return [h for h in self._holders.get(top, []) if not self._part_of_a_name(self._folders[h])]

    def _installed(self, module: str, importing_file: str, name: str = "") -> tuple[list[str], bool]:
        """A module that no folder of the importing file's own holds. Python finds it when the folder around its outermost
        package is one it searches: the top of the repository, or a folder that a project is installed from. That is certain
        for a folder that the project's settings give (``ProjectFolders.installs``). Any other may be searched too."""
        top = module.split(".")[0]
        if top in self.files or module in self.files or top in sys.stdlib_module_names:
            return [module], True
        home = self._projects.around(importing_file)
        sure = self._sure(top)
        if sure:
            found = self._search(sure, module, name)
            own = [m for m in found if m in self.files and self._projects.around(self.files[m]) == home]
            return (own or found or [module]), len(own or found) < 2
        holders = self._loose(top)
        holders = [h for h in holders if f"{h}.{module}" in self.files] or holders
        holders = [h for h in holders if self._projects.around(f"{self._folders[h]}/{top}/") == home] or holders
        return [*(f"{h}.{module}" for h in holders), module], not holders

    def _search(self, folders: list[str], module: str, name: str) -> list[str]:
        """What Python's path finder comes to from these folders: for each part of the dotted name, a package with
        ``__init__.py`` or a module file ends the search; folders without one are together one package, and the next part is
        looked for in each. Several: more than one has the file. None: that part of the package is not in the repository."""
        parts = module.split(".")
        around = [f"{folder}." if folder else "" for folder in folders]
        for n, part in enumerate(parts):
            there = [f"{holder}{part}" for holder in around]
            files = [m for m in there if m in self.files]
            if files:
                return [".".join((m, *parts[n + 1 :])) for m in files]
            around = [f"{m}." for m in there if m in self._folders]
        if not name:
            return [holder[:-1] for holder in around[:1]]
        having = [holder for holder in around if f"{holder}{name}" in self.files] or [
            holder for holder in around if f"{holder}{name}" in self._folders
        ][:1]
        return [holder[:-1] for holder in having]

    def name(self, importing_file: str, dots: int, module: str, name: str = "") -> str:
        """The module as the file index names it; of several the first."""
        return self.options(importing_file, dots, module, name)[0][0]

    def find(self, importing_file: str, dots: int, module: str) -> str | None:
        return self.files.get(self.name(importing_file, dots, module))

    def deciding(self, importing_file: str, dots: int, module: str) -> set[str]:
        """The folders whose being a package or not decides which module it is."""
        if dots:
            return set()
        elsewhere, certain = self._installed(module, importing_file)
        return _packages_that_decide(module, importing_file, self.files, elsewhere if certain else [])

    def places(self, module: str) -> list[str]:
        """Where a file of ``module`` stands or would stand: a package before a module of the same name."""
        top, inner = module.split(".")[0], module.replace(".", "/")
        at_top = top in self.files or module in self.files or top in sys.stdlib_module_names
        folders = [""] if at_top else self._sure(top) or [*self._loose(top), ""]
        stems = [f"{self._folders[h]}/{inner}" if h else inner for h in folders]
        return [place for stem in stems for place in (f"{stem}/__init__.py", f"{stem}.py")]


# ---------------------------------------------------------------------------
# ReExportMap builder
# ---------------------------------------------------------------------------


def _build_reexport_map(modules: ModuleFiles, symbol_table: SymbolTable, repo_path: Path) -> ReExportMap:
    """Pre-compute a map of re-exported names from __init__.py files.

    Each package's exports are worked out again, packages in module order, from the map so far, until a whole pass
    changes nothing. A name re-exported along a chain of packages resolves however long the chain, and the map does not
    depend on the order the packages are visited in: a package's exports only grow as the packages it imports from
    resolve more names. (Packages were visited in set order, each pass reading the map it was filling, and a package
    that had resolved one name was never visited again: what it re-exported from a package visited after it changed with
    the hash seed.)

    Returns:
        {module_path: {exported_name: resolved_qualified_name}}
    """
    packages = sorted(mod for mod, fp in modules.files.items() if fp.endswith("__init__.py"))
    statements = {mod: _init_from_imports(modules.files[mod], modules, repo_path) for mod in packages}
    reexport_map: ReExportMap = {}
    for _ in range(len(packages) + 1):  # a pass that changes the map resolves at least one more hop
        changed = False
        for module_path in packages:
            exports = _init_exports(statements[module_path], modules, symbol_table, reexport_map)
            if exports and exports != reexport_map.get(module_path):
                reexport_map[module_path] = exports
                changed = True
        if not changed:
            break
    return reexport_map


def _init_exports(
    statements: list[tuple[str, RawImport]], modules: ModuleFiles, symbol_table: SymbolTable, existing_map: ReExportMap
) -> dict[str, str]:
    """The names an __init__.py's ``from X import name [as alias]`` statements bind, each under the name the package
    binds (the alias, if any), resolved via:
    1. Direct symbol_table lookup (module:name)
    2. Existing reexport_map lookup (for multi-hop chains)

    A later statement binding the same name wins, as it does when the package runs. A constant that a star import may take over is left
    to ``_module_binding``.
    """
    exports: dict[str, str] = {}
    for resolved, raw in statements:
        for name, alias in raw.imported_names:
            target = symbol_table.get(f"{resolved}:{name}")
            if target and modules.may_be_taken_over(target):
                exports.pop(alias or name, None)
            elif target and target.qualified_name:
                exports[alias or name] = target.qualified_name
            elif resolved in existing_map and name in existing_map[resolved]:
                exports[alias or name] = existing_map[resolved][name]
    return exports


def _init_from_imports(file_path: str, modules: ModuleFiles, repo_path: Path) -> list[tuple[str, RawImport]]:
    """The top-level ``from X import ...`` statements of an ``__init__.py``, each with X as the file index names it; none
    for a file that cannot be read or parsed whole."""
    try:
        source = read_source(repo_path / file_path)
    except OSError:
        return []
    tree = cached_parse(_MODULE_PARSER, source)
    if tree.root_node.has_error:
        return []
    found: list[tuple[str, RawImport]] = []
    for child in tree.root_node.children:
        raw = _parse_import_from_statement(child, file_path) if child.type == "import_from_statement" else None
        for one in modules.name_by_name(raw) if raw is not None else ():
            found.append((modules.name(file_path, one.dot_count, one.module_path, _only_name(one)), one))
    return found


def _package_reads(modules: ModuleFiles, repo_path: Path) -> dict[str, frozenset[str]]:
    """Per package, the ``__init__.py`` files a lookup of a name it re-exports can read: its own, and those of the
    packages it imports from, transitively. Whether a hop resolves or not, its file decided the lookup. With them the
    folders of which it matters whether they are packages."""
    packages = {mod: fp for mod, fp in modules.files.items() if fp.endswith("__init__.py")}
    imports = {mod: _init_from_imports(fp, modules, repo_path) for mod, fp in packages.items()}
    imports_from = {mod: {resolved for resolved, _ in found} & packages.keys() for mod, found in imports.items()}
    decided_by = {
        mod: {packages[mod]}.union(*(modules.deciding(packages[mod], raw.dot_count, raw.module_path) for _, raw in found))
        for mod, found in imports.items()
    }
    reads: dict[str, frozenset[str]] = {}
    for package in packages:
        seen: set[str] = set()
        todo = [package]
        while todo:
            mod = todo.pop()
            if mod not in seen:
                seen.add(mod)
                todo.extend(imports_from[mod] - seen)
        reads[package] = frozenset().union(*(decided_by[mod] for mod in seen))
    return reads


# ---------------------------------------------------------------------------
# Path utilities
# ---------------------------------------------------------------------------


def _file_to_module(file_path: str) -> str:
    """Convert file path to Python module path."""
    p = file_path.removesuffix(".py")
    if p.endswith("/__init__"):
        p = p.removesuffix("/__init__")
    return p.replace("/", ".")


def loaders(graph: KnowledgeGraph, files: Collection[str] | None = None) -> dict[str, str]:
    """Each module that an import of the repository loads (of ``files``, when given) -> one file that does it, always the same one. With
    ``shop.auth.keys`` Python loads ``shop`` and ``shop.auth``, too."""
    found: dict[str, str] = {}
    for edge in graph.get_edges(EdgeType.IMPORTS):
        reader, module = edge.source_id.rsplit(":", 2)[0], graph.get_node(edge.target_id)
        if module is None or not is_python(module) or (files is not None and reader not in files):
            continue
        folder = module.file_path.rpartition("/")[0]
        above = [f"{folder}/__init__.py"] if folder else []
        while "/" in folder:
            folder = folder.rpartition("/")[0]
            above.append(f"{folder}/__init__.py")
        for path in (module.file_path, *above):
            if reader != path:  # a module that names itself is loaded already
                found[path] = min(reader, found.get(path, reader))
    return found


def waits_for(module: str) -> str:
    """What a file reads that asks whether anything loads ``module``, while nothing does: no path, so that only the first loader answers."""
    return f"{module} (not loaded)"


def _resolve_module_path(
    module_path: str,
    file_index: dict[str, str],
) -> str | None:
    """Resolve a dotted module path to a file path via the file index."""
    return file_index.get(module_path)


def _directory_distance(file_a: str, file_b: str) -> int:
    """Count non-shared path components between two file paths."""
    parts_a = Path(file_a).parent.parts
    parts_b = Path(file_b).parent.parts
    shared = 0
    for a, b in zip(parts_a, parts_b):
        if a == b:
            shared += 1
        else:
            break
    return (len(parts_a) - shared) + (len(parts_b) - shared)


# ---------------------------------------------------------------------------
# Import metadata deserialization (from parser cache)
# ---------------------------------------------------------------------------


def _imports_of(node: Node, repo_path: Path) -> list[RawImport]:
    if node.metadata and "py_imports" in node.metadata:
        return _build_raw_imports_from_metadata(node.file_path, node.metadata["py_imports"])
    return _extract_imports_from_file(node.file_path, repo_path)


def _build_raw_imports_from_metadata(file_path: str, py_imports: list[dict]) -> list[RawImport]:
    """Convert cached import metadata dicts back into RawImport objects.

    The parser stores imports as serializable dicts on File node metadata.
    This reconstructs the same RawImport objects that _extract_imports_from_file would produce.
    """
    results: list[RawImport] = []
    for rec in py_imports:
        names: list[tuple[str, str | None]] = [(n[0], n[1] if len(n) > 1 else None) for n in rec.get("names", [])]
        at: list[list[int]] = rec.get("at") or []  # the module, then the names
        results.append(
            RawImport(
                source_file=file_path,
                module_path=rec["module_path"],
                imported_names=names,
                import_style=rec.get("style", "import"),
                is_relative=rec.get("is_relative", False),
                dot_count=rec.get("dot_count", 0),
                is_star=rec.get("is_star", False),
                line=rec.get("line", 0),
                deferred=bool(rec.get("deferred", False)),
                branch=bool(rec.get("branch", False)),
                at=at[0] if at else None,
                names_at={name: [where for each, where in zip(names, at[1:]) if each == name] for name in names},
            )
        )
    return results


# ---------------------------------------------------------------------------
# Import extraction (tree-sitter) -- fallback when metadata not cached
# ---------------------------------------------------------------------------


def _extract_imports_from_file(file_path: str, repo_path: Path) -> list[RawImport]:
    """Extract all import statements from a Python file via tree-sitter."""
    try:
        source = read_source(repo_path / file_path)
    except OSError:
        return []

    tree = cached_parse(_MODULE_PARSER, source)

    if tree.root_node.has_error:
        return []

    imports: list[RawImport] = []
    for child in tree.root_node.children:
        if child.type == "import_statement":
            imports.extend(_parse_import_statement(child, file_path))

        elif child.type == "import_from_statement":
            raw = _parse_import_from_statement(child, file_path)
            if raw is not None:
                imports.append(raw)

        elif child.type == "if_statement" and _is_type_checking_block(child):
            imports.extend(_extract_from_block(child, file_path))

        elif child.type == "try_statement":
            imports.extend(_extract_from_try_block(child, file_path))

        # Skip future_import_statement entirely (compiler directive, not dependency)

    return imports


def _parse_import_statement(node: Any, file_path: str) -> list[RawImport]:
    """Parse `import X`, `import X.Y.Z`, `import X as Y`.

    Returns a list because `import X, Y` creates multiple imports.
    """
    results: list[RawImport] = []
    line = node.start_point[0] + 1

    for child in node.named_children:
        if child.type == "dotted_name":
            module_path = child.text.decode("utf-8", errors="replace")
            results.append(
                RawImport(
                    source_file=file_path,
                    module_path=module_path,
                    imported_names=[],
                    import_style="import",
                    is_relative=False,
                    dot_count=0,
                    is_star=False,
                    line=line,
                )
            )
        elif child.type == "aliased_import":
            dotted = None
            alias = None
            for sub in child.named_children:
                if sub.type == "dotted_name":
                    dotted = sub.text.decode("utf-8", errors="replace")
                elif sub.type == "identifier" and dotted is not None:
                    alias = sub.text.decode("utf-8", errors="replace")
            if dotted:
                results.append(
                    RawImport(
                        source_file=file_path,
                        module_path=dotted,
                        imported_names=[(dotted.rsplit(".", 1)[-1], alias)],
                        import_style="import",
                        is_relative=False,
                        dot_count=0,
                        is_star=False,
                        line=line,
                    )
                )

    return results


def _parse_import_from_statement(node: Any, file_path: str) -> RawImport | None:
    """Parse `from X import Y, Z`, `from .X import Y`, etc.

    Returns None for star imports (from X import *).
    """
    line = node.start_point[0] + 1
    module_path = ""
    is_relative = False
    dot_count = 0
    imported_names: list[tuple[str, str | None]] = []

    # Track whether we've found the module path yet
    module_found = False

    for child in node.named_children:
        if child.type == "relative_import":
            is_relative = True
            for sub in child.children:
                if sub.type == "import_prefix":
                    dot_count = len(sub.text.decode("utf-8", errors="replace"))
                elif sub.type == "dotted_name":
                    module_path = sub.text.decode("utf-8", errors="replace")
            module_found = True

        elif child.type == "dotted_name" and not module_found:
            module_path = child.text.decode("utf-8", errors="replace")
            module_found = True

        elif child.type == "dotted_name" and module_found:
            # This is an imported name
            name = child.text.decode("utf-8", errors="replace")
            imported_names.append((name, None))

        elif child.type == "aliased_import":
            original = None
            alias = None
            for sub in child.named_children:
                if sub.type in ("dotted_name", "identifier") and original is None:
                    original = sub.text.decode("utf-8", errors="replace")
                elif sub.type == "identifier" and original is not None:
                    alias = sub.text.decode("utf-8", errors="replace")
            if original:
                imported_names.append((original, alias))

        elif child.type == "wildcard_import":
            return None  # Skip star imports

    import_style = "relative" if is_relative else "from_import"

    return RawImport(
        source_file=file_path,
        module_path=module_path,
        imported_names=imported_names,
        import_style=import_style,
        is_relative=is_relative,
        dot_count=dot_count,
        is_star=False,
        line=line,
    )


def _is_type_checking_block(if_node: Any) -> bool:
    """Check if an if_statement is a TYPE_CHECKING block."""
    for child in if_node.named_children:
        if child.type == "identifier":
            if child.text.decode("utf-8", errors="replace") == "TYPE_CHECKING":
                return True
        elif child.type == "attribute":
            text = child.text.decode("utf-8", errors="replace")
            if text.endswith("TYPE_CHECKING"):
                return True
    return False


def _extract_from_block(if_node: Any, file_path: str) -> list[RawImport]:
    """Extract imports from the block child of an if_statement (TYPE_CHECKING)."""
    imports: list[RawImport] = []
    for child in if_node.children:
        if child.type == "block":
            for stmt in child.children:
                if stmt.type == "import_statement":
                    imports.extend(_parse_import_statement(stmt, file_path))
                elif stmt.type == "import_from_statement":
                    raw = _parse_import_from_statement(stmt, file_path)
                    if raw is not None:
                        imports.append(raw)
            break  # Only process the first block (the if body)
    return imports


def _extract_from_try_block(try_node: Any, file_path: str) -> list[RawImport]:
    """Extract imports from the try body only (not except clauses)."""
    imports: list[RawImport] = []
    for child in try_node.children:
        if child.type == "block":
            for stmt in child.children:
                if stmt.type == "import_statement":
                    imports.extend(_parse_import_statement(stmt, file_path))
                elif stmt.type == "import_from_statement":
                    raw = _parse_import_from_statement(stmt, file_path)
                    if raw is not None:
                        imports.append(raw)
            break  # Only process the FIRST block (try body), not except clauses
    return imports


# ---------------------------------------------------------------------------
# Import resolution
# ---------------------------------------------------------------------------


def _resolve_import(
    imp: RawImport,
    resolved_module: str,
    modules: ModuleFiles,
    suffix_index: dict[str, list[str]],
    symbol_table: SymbolTable,
    external_modules: dict[str, Node],
    graph: KnowledgeGraph,
    repo_path: Path,
    reexports: _ReExports,
) -> list[Edge]:
    """Resolve a single RawImport into IMPORTS edges."""
    edges: list[Edge] = []
    source_node_id = f"{imp.source_file}:{Path(imp.source_file).name}:File"

    file_index = modules.files
    import_style = "relative" if imp.is_relative else imp.import_style

    # Determine if this is an internal or external import
    root_pkg = resolved_module.split(".")[0] if resolved_module else ""
    # An indexed script sibling can live under a dot-prefixed directory such as .github.
    # Its repository module key then starts with a dot, even though the import is absolute.
    is_internal = resolved_module in file_index or root_pkg in modules.roots

    if not is_internal:
        # External: create/reuse ExternalModule node
        if root_pkg:
            ext_node = _get_or_create_external(root_pkg, external_modules, graph)
            edges.append(
                Edge(
                    source_id=source_node_id,
                    target_id=ext_node.id,
                    type=EdgeType.IMPORTS,
                    confidence=1.0,
                    metadata={
                        "import_style": import_style,
                        "import_path": imp.module_path if imp.module_path else resolved_module,
                        "is_reexport": False,
                        "alias": imp.imported_names[0][1] if imp.imported_names else None,
                    },
                )
            )
        return edges

    # Internal import handling
    if imp.import_style == "import" and not imp.imported_names:
        # `import X` or `import X.Y.Z` -- target is the File node
        target_file = _resolve_module_path(resolved_module, file_index)
        if target_file:
            target_id = f"{target_file}:{Path(target_file).name}:File"
            edges.append(
                Edge(
                    source_id=source_node_id,
                    target_id=target_id,
                    type=EdgeType.IMPORTS,
                    confidence=1.0,
                    metadata={
                        "import_style": import_style,
                        "import_path": imp.module_path,
                        "is_reexport": False,
                        "alias": None,
                    },
                )
            )
        else:
            # Try suffix matching
            result = _resolve_suffix(resolved_module, suffix_index, imp.source_file)
            if result:
                matched_module, confidence = result
                target_file = file_index[matched_module]
                target_id = f"{target_file}:{Path(target_file).name}:File"
                edges.append(
                    Edge(
                        source_id=source_node_id,
                        target_id=target_id,
                        type=EdgeType.IMPORTS,
                        confidence=confidence,
                        metadata={
                            "import_style": import_style,
                            "import_path": imp.module_path,
                            "is_reexport": False,
                            "alias": None,
                        },
                    )
                )
            else:
                logger.debug("Unresolvable internal import: %s in %s", imp.module_path, imp.source_file)
        return edges

    if imp.import_style == "import" and imp.imported_names:
        # `import X.Y.Z as alias` -- target is the File node for X.Y.Z
        target_file = _resolve_module_path(resolved_module, file_index)
        if target_file:
            target_id = f"{target_file}:{Path(target_file).name}:File"
            alias = imp.imported_names[0][1] if imp.imported_names else None
            edges.append(
                Edge(
                    source_id=source_node_id,
                    target_id=target_id,
                    type=EdgeType.IMPORTS,
                    confidence=1.0,
                    metadata={
                        "import_style": import_style,
                        "import_path": imp.module_path,
                        "is_reexport": False,
                        "alias": alias,
                    },
                )
            )
        return edges

    # from_import or relative: resolve module, then look up each imported name
    for name, alias in dict.fromkeys(imp.imported_names):
        edge = _resolve_imported_name(
            name,
            alias,
            resolved_module,
            imp,
            import_style,
            source_node_id,
            modules,
            symbol_table,
            repo_path,
            reexports,
        )
        if edge:
            edge.metadata.update(written_at(imp.places(name, alias)))
            edges.append(edge)

    return edges


def _resolve_imported_name(
    name: str,
    alias: str | None,
    resolved_module: str,
    imp: RawImport,
    import_style: str,
    source_node_id: str,
    modules: ModuleFiles,
    symbol_table: SymbolTable,
    repo_path: Path,
    reexports: _ReExports,
) -> Edge | None:
    """Resolve a single imported name from a from-import to an Edge."""
    # Tier 1: exact match in symbol table
    candidate = f"{resolved_module}:{name}"
    target = symbol_table.get(candidate)
    if target and not (
        modules.may_be_taken_over(target)
        and isinstance(_module_binding(name, target.file_path, modules, symbol_table, repo_path, reexports), Node)
    ):
        return Edge(
            source_id=source_node_id,
            target_id=target.id,
            type=EdgeType.IMPORTS,
            confidence=1.0,
            metadata={
                "import_style": import_style,
                "import_path": imp.module_path if imp.module_path else resolved_module,
                "is_reexport": False,
                "alias": alias,
            },
        )

    # Tier 2: re-export via pre-computed map
    target_file = _resolve_module_path(resolved_module, modules.files)
    if target_file and target_file.endswith("__init__.py"):
        target_qname = reexports.lookup(resolved_module, name)
        target = symbol_table.get(target_qname) if target_qname else None
        if target:
            return Edge(
                source_id=source_node_id,
                target_id=target.id,
                type=EdgeType.IMPORTS,
                confidence=0.8,
                metadata={
                    "import_style": import_style,
                    "import_path": imp.module_path if imp.module_path else resolved_module,
                    "is_reexport": True,
                    "alias": alias or _another_name(name, target),
                },
            )

    # Tier 2b: check if imported name is a submodule (from pkg import submod)
    submodule_path = f"{resolved_module}.{name}"
    sub_file = _resolve_module_path(submodule_path, modules.files)
    if sub_file:
        target_id = f"{sub_file}:{Path(sub_file).name}:File"
        return Edge(
            source_id=source_node_id,
            target_id=target_id,
            type=EdgeType.IMPORTS,
            confidence=1.0,
            metadata={
                "import_style": import_style,
                "import_path": imp.module_path if imp.module_path else resolved_module,
                "is_reexport": False,
                "alias": alias,
            },
        )

    # Tier 3: how the module binds the name (pipeline.module_scope): its own import of it leads to the definition.
    # Never a definition elsewhere found by name only: astropy's ``from .core import any``, core.py no longer binding
    # ``any``, went to a vendored configobj's ``any``, so the ImportError looked like a resolved import.
    bound = _module_binding(name, target_file, modules, symbol_table, repo_path, reexports) if target_file else True
    if isinstance(bound, Node):
        return Edge(
            source_id=source_node_id,
            target_id=bound.id,
            type=EdgeType.IMPORTS,
            confidence=0.8,
            metadata={
                "import_style": import_style,
                "import_path": imp.module_path if imp.module_path else resolved_module,
                "is_reexport": True,
                "alias": alias or _another_name(name, bound),
            },
        )

    # Fallback: a name the module defines without a node (a type alias, a constant): the edge records the dependency
    # on the module's File, and ``name_without_node`` says it binds neither the module nor the name to that File.
    if target_file:
        target_id = f"{target_file}:{Path(target_file).name}:File"
        return Edge(
            source_id=source_node_id,
            target_id=target_id,
            type=EdgeType.IMPORTS,
            confidence=0.8,
            metadata={
                "import_style": import_style,
                "import_path": imp.module_path if imp.module_path else resolved_module,
                "is_reexport": False,
                "alias": alias,
                "name_without_node": name,
                # The module does not bind the name at all: running the import raises ImportError.
                **({"unbound": True} if bound is False else {}),
            },
        )

    logger.debug("Unresolvable name '%s' from '%s' in %s", name, resolved_module, imp.source_file)
    return None


def _another_name(name: str, target: Node) -> str | None:
    """The name that ``from pkg import load`` binds, where what the package gives has another one: ``from ._impl import _load as load``."""
    return name if name != target.name else None


# ---------------------------------------------------------------------------
# Relative import resolution
# ---------------------------------------------------------------------------


# Names every module has without binding them.
_MODULE_ATTRIBUTES = frozenset({
    "__doc__", "__name__", "__file__", "__package__", "__spec__", "__loader__", "__path__", "__builtins__", "__dict__",
    "__cached__", "__annotations__",
})


def _module_binding(
    name: str, module_file: str, modules: ModuleFiles, symbol_table: SymbolTable, repo_path: Path, reexports: _ReExports
) -> Node | bool:
    """What ``from <module_file> import name`` binds, the name having no node there: the definition the module's own
    imports lead to (a Node); True when the module binds it otherwise (an assignment, ``import x``) or that can't be
    told (unparsable, a star import from outside the index, a module that binds names dynamically: ``__getattr__``,
    ``globals()``); False when the module does not bind it. Every module it reads joins *read*: the importer's import
    sources, so a refresh resolves the importer again when one of them changes where the name comes from.

    Modules may import a name from each other in a circle: one that is asked again while its answer is open can't tell."""
    first = (module_file, name)
    answers: dict[tuple[str, str], Node | bool] = {first: True}
    open_questions = [(first, _binding(*first, modules, symbol_table, repo_path, reexports))]
    answer: Node | bool | None = None
    while open_questions:
        question, work = open_questions[-1]
        try:
            asked = next(work) if answer is None else work.send(answer)
        except StopIteration as done:
            answer = answers[question] = done.value
            open_questions.pop()
            continue
        answer = answers.get(asked)
        if answer is None:
            answers[asked] = True
            open_questions.append((asked, _binding(*asked, modules, symbol_table, repo_path, reexports)))
    return answers[first]


#: Asks what another (module file, name) binds, is sent the answer, and returns its own.
_Binding = Generator[tuple[str, str], Node | bool, Node | bool]


def _binding(
    module_file: str, name: str, modules: ModuleFiles, symbol_table: SymbolTable, repo_path: Path, reexports: _ReExports
) -> _Binding:
    """One module's part of ``_module_binding``."""
    reexports.read.add(module_file)
    scope = reexports.scope(module_file)
    if scope is None:
        return True
    if name in scope.imports:
        dots, module, original = scope.imports[name]
        return (yield from _imported_binding(module_file, dots, module, original, modules, symbol_table, reexports))
    own = name in scope.names or name in _MODULE_ATTRIBUTES or _maybe_submodule(name, module_file, reexports)
    maybe = own or scope.dynamic
    for dots, module in reversed(scope.after.get(name, ()) if own else scope.stars):  # the last star import that binds the name wins
        source = modules.find(module_file, dots, module)
        there = reexports.scope(source) if source is not None else None
        if source is not None and there is not None and not there.gives(name):
            reexports.read.add(source)
            continue
        found = yield from _imported_binding(module_file, dots, module, name, modules, symbol_table, reexports)
        if isinstance(found, Node) or (there is not None and (name in there.names or name in there.imports)):
            return found
        maybe = maybe or found
    return maybe or _stub_binds(name, module_file, repo_path, reexports.held)


def _stub_binds(name: str, module_file: str, repo_path: Path, held: frozenset[str] | None) -> bool:
    """A ``.pyi`` stub next to the module may declare what the module makes at run time (generated gRPC stubs:
    ``AgentRpcAsyncStub`` only in ``agent_worker_pb2_grpc.pyi``), and type checkers read the stub."""
    stub_file = Path(module_file).with_suffix(".pyi")
    there = stub_file.as_posix() in held if held is not None else not leads_out(repo_path, [str(stub_file)])
    repo_files.look_for_held(repo_path / stub_file, there)
    stub = read_module_scope(repo_path / stub_file) if there else None
    return stub is not None and (name in stub.names or name in stub.imports or bool(stub.stars) or stub.dynamic)


def _maybe_submodule(name: str, module_file: str, reexports: _ReExports) -> bool:
    """A package can import a submodule the index does not hold: a compiled extension (``_np_utils.*.so``, its
    ``.pyx``/``.c`` source), a folder without ``__init__.py``."""
    if not module_file.endswith("__init__.py"):
        return False
    repo_files.look_for_module(f"{module_file.removesuffix('__init__.py')}{name}")
    beside = reexports.beside(module_file)
    return beside is None or name in beside


def _imported_binding(
    module_file: str, dots: int, module: str, name: str, modules: ModuleFiles, symbol_table: SymbolTable, reexports: _ReExports
) -> _Binding:
    """What ``from <dots><module> import name`` in module_file binds."""
    reexports.read |= modules.deciding(module_file, dots, module)
    source = modules.name(module_file, dots, module, name)
    source_file = modules.files.get(source)
    if source_file is None:
        return True  # outside the index: bound to something not followed here
    node = symbol_table.get(f"{source}:{name}")
    if node is not None and modules.may_be_taken_over(node):
        other = yield source_file, name
        return other if isinstance(other, Node) else node
    if node is not None:
        return node
    if f"{source}.{name}" in modules.files:
        return True  # a submodule
    return (yield source_file, name)


def _resolve_relative_import(
    importing_file: str,
    dot_count: int,
    relative_module: str | None,
) -> str:
    """Convert relative import to absolute module path."""
    parts = importing_file.removesuffix(".py").split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    else:
        parts = parts[:-1]  # Remove filename
    for _ in range(dot_count - 1):
        if parts:
            parts.pop()
    base = ".".join(parts)
    if relative_module:
        return f"{base}.{relative_module}" if base else relative_module
    return base


# ---------------------------------------------------------------------------
# External module handling
# ---------------------------------------------------------------------------


def _get_or_create_external(
    root_package: str,
    external_modules: dict[str, Node],
    graph: KnowledgeGraph,
) -> Node:
    """Get or create an ExternalModule placeholder node."""
    if root_package in external_modules:
        return external_modules[root_package]
    node_id = f"<external>:{root_package}:ExternalModule"
    node = graph.get_node(node_id)  # an update finds the one that another language's files import too
    if node is None:
        node = Node(id=node_id, name=root_package, kind=NodeKind.EXTERNAL_MODULE, file_path="<external>")
        graph.add_node(node)
    external_modules[root_package] = node
    return node


# ---------------------------------------------------------------------------
# Suffix matching
# ---------------------------------------------------------------------------


def _resolve_suffix(
    module_path: str,
    suffix_index: dict[str, list[str]],
    importing_file: str,
) -> tuple[str, float] | None:
    """Suffix-based fallback: find module by base name, pick nearest."""
    base = module_path.rsplit(".", 1)[-1]
    candidates = suffix_index.get(base)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0], 0.8
    # Multiple candidates: pick nearest by directory distance; a tie goes to the first in file path order
    best = min(candidates, key=lambda c: _directory_distance(importing_file, c.replace(".", "/")))
    return best, 0.5
