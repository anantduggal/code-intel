"""Resolve Python imports into IMPORTS edges with confidence scoring.

Pipeline stage: takes a KnowledgeGraph with File + symbol nodes and a SymbolTable,
resolves import statements to target nodes, and creates IMPORTS edges with
ExternalModule placeholder nodes for third-party/stdlib imports.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from collections.abc import Generator, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import repo_files
from pipeline.module_scope import ModuleScope, read_module_scope
from pipeline.parse_cache import cached_parse
from pipeline.py_imports import ImportChoice, import_bindings
from pipeline.scan import leads_out
from pipeline.symbol_table import SymbolTable

logger = logging.getLogger(__name__)

PY_LANGUAGE = Language(tree_sitter_python.language())
_MODULE_PARSER = Parser(PY_LANGUAGE)

# Type alias for pre-computed re-export map: {module_path: {exported_name: resolved_qualified_name}}
ReExportMap = dict[str, dict[str, str]]


@dataclass
class _ReExports:
    """The names packages re-export, and per package the ``__init__.py`` files a lookup in it reads: its own and those
    of the packages it imports from, transitively (a hop that resolves nothing was still read). ``read`` gathers what
    the lookups since the last ``take`` read, and the modules ``_module_binding`` followed: the import sources of the
    file being resolved. ``held``: the files git holds, None without such a list."""

    names: ReExportMap
    reads: dict[str, frozenset[str]]
    held: frozenset[str] | None = None
    read: set[str] = field(default_factory=set)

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
    modules = ModuleFiles(graph)
    suffix_index = _build_suffix_index(modules.files, _first_paths(graph))

    # Pass 1a: build re-export map
    reexport_map = _build_reexport_map(modules, symbol_table, repo_path)
    logger.info(
        "ReExportMap: %d packages with %d total re-exports",
        len(reexport_map),
        sum(len(v) for v in reexport_map.values()),
    )
    reexports = _ReExports(reexport_map, _package_reads(modules, repo_path), None if files is None else frozenset(files))

    # Pass 1b: extract raw imports from all files
    # Prefer pre-cached metadata from parser (no file re-read); fall back to disk
    all_imports: list[RawImport] = []
    # file -> the __init__.py files its imports were looked up in, and the folders of which it matters whether they are packages
    sources: dict[str, set[str]] = {}
    cache_hits = 0
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.file_path.endswith(".py"):
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        if node.metadata:
            for key in ("unbound_imports", "import_choices"):  # this resolution finds them again
                node.metadata.pop(key, None)
        sources[node.file_path] = set()
        if node.metadata and "py_imports" in node.metadata:
            imports = _build_raw_imports_from_metadata(node.file_path, node.metadata["py_imports"])
            cache_hits += 1
        else:
            imports = _extract_imports_from_file(node.file_path, repo_path)
        all_imports.extend(imports)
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
    module_scope_pairs: set[tuple[str, str, str | None]] = set()
    choices = _ImportChoices(graph)
    bound: dict[str, list[str]] = {path: [] for path in sources}  # file -> all that a reader of its imports can see
    for imp in _with_star_names(sorted(all_imports, key=lambda i: i.deferred), modules, repo_path, sources):
        module_file = modules.find(imp.source_file, imp.dot_count, imp.module_path)
        if imp.is_star:
            bound[imp.source_file].append(repr(("*", imp.dot_count, imp.module_path, module_file)))  # what a reader's lookup follows
        if imp.is_star and not imp.imported_names:
            continue
        edges = [] if imp.is_star and module_file is None else _resolve_import(
            imp,
            modules,
            suffix_index,
            symbol_table,
            external_modules,
            graph,
            repo_path,
            reexports,
        )
        sources[imp.source_file] |= reexports.take() | modules.deciding(imp.source_file, imp.dot_count, imp.module_path)
        choices.add(imp, edges, module_file)
        if imp.is_star:  # the names it binds are looked up when one is used (``_ClassResolver.star_member``)
            continue
        for edge in edges:
            if edge.metadata.pop("unbound", False):
                _record_unbound(graph, edge, imp)
            if imp.dot_count > 1:
                edge.metadata["dots"] = imp.dot_count  # ``from ..m import x`` is another module than ``from .m import x``
            pair = (edge.source_id, edge.target_id, edge.metadata.get("alias"))
            if imp.deferred:
                if pair in module_scope_pairs:
                    continue
                edge.metadata["deferred"] = True
            else:
                module_scope_pairs.add(pair)
            graph.add_edge(edge)
            bound[imp.source_file].append(repr((edge.target_id, edge.confidence, sorted(edge.metadata.items()))))
    for path, names in choices.record().items():
        bound[path].append(repr(sorted(names.items())))
    _keep_import_sources(graph, sources)
    for path, seen in bound.items():
        graph.set_import_digest(path, hashlib.sha256("\n".join(sorted(seen)).encode()).hexdigest()[:16])

    return graph


def _with_star_names(imports: list[RawImport], modules: ModuleFiles, repo_path: Path, sources: dict[str, set[str]]) -> Iterator[RawImport]:
    """The imports, a star import at module scope with the names it binds, so that it is a choice for each like a named
    import. One whose module cannot be read may bind any name that another star import of the file does. Where every
    import on the way runs there is no choice: the names are looked up when one is used."""
    star_names = _StarNames(modules, repo_path)
    stars: dict[str, list[tuple[RawImport, _Given]]] = {}
    for imp in imports:
        if imp.is_star and not imp.deferred:
            given = star_names.of(modules.find(imp.source_file, imp.dot_count, imp.module_path))
            sources[imp.source_file] |= given.read
            stars.setdefault(imp.source_file, []).append((imp, given))
    named: dict[int, list[RawImport]] = {}
    for path, found in stars.items():
        if not any(imp.branch or given.branched or not given.all_known for imp, given in found):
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


class _ImportChoices:
    """What a module-level name may be when imports in branches bind it too (``try`` / ``except ImportError``, ``if`` /
    ``else``). Which of them runs last is not told by the source, so none is picked: each is a choice. An import outside
    any branch settles the name again, but one of a name that has choices in its own module takes them all."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        self._graph = graph
        self._files = {n.file_path: n.id for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
        # (file, name) -> each import that may bind it, with the (file, name) it takes when that is in the repository
        self._bound: dict[tuple[str, str], list[tuple[ImportChoice, tuple[str, str] | None]]] = {}

    def add(self, imp: RawImport, edges: list[Edge], module_file: str | None) -> None:
        """Take in one import of a file, in source order: the edges it resolved to, and the file of its module."""
        if imp.deferred:
            return
        targets = {name: target for edge in edges for name, target in import_bindings(edge, self._files)}
        for name, alias in imp.imported_names or [(imp.module_path.split(".", 1)[0], None)]:
            target = targets.get(alias or name)
            choice = ImportChoice(target=target, module="." * imp.dot_count + imp.module_path)
            own = imp.import_style == "import" or module_file is None or (target or "").startswith(f"{module_file}:")
            taken = None if own or module_file is None else (module_file, name)
            found = self._bound.setdefault((imp.source_file, alias or name), [])
            if not imp.branch:
                found.clear()
            found.append((choice, taken))

    def record(self) -> dict[str, dict[str, list[ImportChoice]]]:
        """Keep on each File the names with several choices, and return them by file."""
        several: dict[str, dict[str, list[ImportChoice]]] = {}
        for (path, name), bound in self._bound.items():
            found = [c for choice, taken in reversed(bound) for c in self._followed(choice, taken)]
            distinct = {choice["target"] or choice["module"]: choice for choice in reversed(found)}
            if len(distinct) > 1:
                several.setdefault(path, {})[name] = list(reversed(distinct.values()))
        for path, names in several.items():
            node = self._graph.get_node(self._files.get(path, ""))
            if node is not None:
                node.metadata = {**(node.metadata or {}), "import_choices": names}
        return several

    def _followed(self, choice: ImportChoice, taken: tuple[str, str] | None) -> list[ImportChoice]:
        """What an import of ``taken`` may bind: followed from module to module, each looked at once."""
        found: dict[str, ImportChoice] = {}
        todo, seen = [(choice["target"], taken)], {taken}
        while todo:
            target, key = todo.pop()
            further = self._last(key) if key is not None else []
            if not further:
                found.setdefault(target or choice["module"], ImportChoice(target=target, module=choice["module"]))
            for there, after in reversed(further):
                if after is None or after not in seen:
                    seen.add(after)
                    todo.append((there["target"] or (target if len(further) == 1 else None), after))
        return list(found.values()) or [choice]

    def _last(self, key: tuple[str, str]) -> list[tuple[ImportChoice, tuple[str, str] | None]]:
        """The choices of a name in its module, the last in the source first, and the (file, name) each takes."""
        if key in self._bound:
            return self._bound[key][::-1]
        # no import binds it, or an update that did not resolve this file again
        node = self._graph.get_node(self._files.get(key[0], ""))
        choices = ((node.metadata or {}).get("import_choices") or {}).get(key[1]) if node is not None else None
        return [(choice, None) for choice in choices or ()]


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


_SOURCE_ROOT_DIRS = ("src", "lib")


def _build_source_root_packages(file_index: dict[str, str], root_packages: set[str]) -> dict[str, str]:
    """Map top-level package name -> source root for the src layout.

    A top-level ``src/`` or ``lib/`` folder that is not itself a package holds
    packages imported without that prefix (``src/shop/tax.py`` is ``shop.tax``).
    A package of the same name at the repo root wins.
    """
    found: dict[str, str] = {}
    for source_root in _SOURCE_ROOT_DIRS:
        if file_index.get(source_root, "").endswith("__init__.py"):
            continue  # src/ is itself a package: imported as ``src.x``
        prefix = source_root + "."
        for module_path in file_index:
            if module_path.startswith(prefix):
                top = module_path[len(prefix):].split(".", 1)[0]
                if top not in root_packages:
                    found.setdefault(top, source_root)
    return found


def _under_source_root(module: str, root_packages: set[str], source_root_packages: dict[str, str]) -> str:
    """The module as the index names it. src layout: ``shop.tax`` lives at src/shop/tax.py, indexed as
    ``src.shop.tax``."""
    root = module.split(".")[0]
    return f"{source_root_packages[root]}.{module}" if root not in root_packages and root in source_root_packages else module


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


def _packages_that_decide(module: str, importing_file: str, file_index: dict[str, str], elsewhere: str) -> set[str]:
    """The folders around ``importing_file`` whose being a package or not decides whether it imports a module that stands
    in one of them (``_on_own_path``) or the one ``elsewhere``."""
    root = module.split(".")[0]
    folders = importing_file.split("/")[:-1]
    around = [".".join(folders[:n]) for n in range(len(folders), 0, -1)]
    holding = [n for n, folder in enumerate(around) if f"{folder}.{root}" in file_index and f"{folder}.{module}" != elsewhere]
    if not holding or root in sys.stdlib_module_names:
        return set()
    return {folder.replace(".", "/") for folder in around[: holding[-1] + 1]}


class ModuleFiles:
    """Which module, and which repository file, ``from <dots><module> import ...`` in a file reads."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        self.files = _build_file_index(graph)
        self.roots = _build_root_packages(graph)
        self._source_roots = _build_source_root_packages(self.files, self.roots)

    def name(self, importing_file: str, dots: int, module: str) -> str:
        """The module as the file index names it."""
        if dots:
            return _resolve_relative_import(importing_file, dots, module or None)
        own = _on_own_path(module, importing_file, self.files)
        return own or _under_source_root(module, self.roots, self._source_roots)

    def find(self, importing_file: str, dots: int, module: str) -> str | None:
        return self.files.get(self.name(importing_file, dots, module))

    def deciding(self, importing_file: str, dots: int, module: str) -> set[str]:
        """The folders whose being a package or not decides which module it is."""
        elsewhere = _under_source_root(module, self.roots, self._source_roots)
        return set() if dots else _packages_that_decide(module, importing_file, self.files, elsewhere)

    def places(self, module: str) -> tuple[str, str]:
        """Where the file of ``module`` stands or would stand: a package before a module of the same name."""
        path = _under_source_root(module, self.roots, self._source_roots).replace(".", "/")
        return f"{path}/__init__.py", f"{path}.py"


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
            exports = _init_exports(statements[module_path], symbol_table, reexport_map)
            if exports and exports != reexport_map.get(module_path):
                reexport_map[module_path] = exports
                changed = True
        if not changed:
            break
    return reexport_map


def _init_exports(
    statements: list[tuple[str, RawImport]], symbol_table: SymbolTable, existing_map: ReExportMap
) -> dict[str, str]:
    """The names an __init__.py's ``from X import name [as alias]`` statements bind, each under the name the package
    binds (the alias, if any), resolved via:
    1. Direct symbol_table lookup (module:name)
    2. Existing reexport_map lookup (for multi-hop chains)

    A later statement binding the same name wins, as it does when the package runs.
    """
    exports: dict[str, str] = {}
    for resolved, raw in statements:
        for name, alias in raw.imported_names:
            target = symbol_table.get(f"{resolved}:{name}")
            if target and target.qualified_name:
                exports[alias or name] = target.qualified_name
            elif resolved in existing_map and name in existing_map[resolved]:
                exports[alias or name] = existing_map[resolved][name]
    return exports


def _init_from_imports(file_path: str, modules: ModuleFiles, repo_path: Path) -> list[tuple[str, RawImport]]:
    """The top-level ``from X import ...`` statements of an ``__init__.py``, each with X as the file index names it; none
    for a file that cannot be read or parsed whole."""
    try:
        source = (repo_path / file_path).read_bytes()
    except OSError:
        return []
    tree = cached_parse(_MODULE_PARSER, source)
    if tree.root_node.has_error:
        return []
    found: list[tuple[str, RawImport]] = []
    for child in tree.root_node.children:
        raw = _parse_import_from_statement(child, file_path) if child.type == "import_from_statement" else None
        if raw is not None:
            found.append((modules.name(file_path, raw.dot_count, raw.module_path), raw))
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


def _build_raw_imports_from_metadata(file_path: str, py_imports: list[dict]) -> list[RawImport]:
    """Convert cached import metadata dicts back into RawImport objects.

    The parser stores imports as serializable dicts on File node metadata.
    This reconstructs the same RawImport objects that _extract_imports_from_file would produce.
    """
    results: list[RawImport] = []
    for rec in py_imports:
        results.append(
            RawImport(
                source_file=file_path,
                module_path=rec["module_path"],
                imported_names=[(n[0], n[1] if len(n) > 1 else None) for n in rec.get("names", [])],
                import_style=rec.get("style", "import"),
                is_relative=rec.get("is_relative", False),
                dot_count=rec.get("dot_count", 0),
                is_star=rec.get("is_star", False),
                line=rec.get("line", 0),
                deferred=bool(rec.get("deferred", False)),
                branch=bool(rec.get("branch", False)),
            )
        )
    return results


# ---------------------------------------------------------------------------
# Import extraction (tree-sitter) -- fallback when metadata not cached
# ---------------------------------------------------------------------------


def _extract_imports_from_file(file_path: str, repo_path: Path) -> list[RawImport]:
    """Extract all import statements from a Python file via tree-sitter."""
    try:
        source = (repo_path / file_path).read_bytes()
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
    resolved_module = modules.name(imp.source_file, imp.dot_count, imp.module_path)
    import_style = "relative" if imp.is_relative else imp.import_style

    # Determine if this is an internal or external import
    root_pkg = resolved_module.split(".")[0] if resolved_module else ""
    is_internal = root_pkg in modules.roots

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
    for name, alias in imp.imported_names:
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
    if target:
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
                    "alias": alias,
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
                "alias": alias,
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
    scope = read_module_scope(repo_path / module_file)
    if scope is None:
        return True
    if name in scope.imports:
        dots, module, original = scope.imports[name]
        return (yield from _imported_binding(module_file, dots, module, original, modules, symbol_table, reexports))
    if name in scope.names or name in _MODULE_ATTRIBUTES or _maybe_submodule(name, module_file, repo_path):
        return True
    maybe = scope.dynamic
    for dots, module in reversed(scope.stars):  # the last star import that binds the name wins
        source = modules.find(module_file, dots, module)
        there = read_module_scope(repo_path / source) if source is not None else None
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


def _maybe_submodule(name: str, module_file: str, repo_path: Path) -> bool:
    """A package can import a submodule the index does not hold: a compiled extension (``_np_utils.*.so``, its
    ``.pyx``/``.c`` source), a folder without ``__init__.py``."""
    if not module_file.endswith("__init__.py"):
        return False
    repo_files.look_for_module(f"{module_file.removesuffix('__init__.py')}{name}")
    try:
        return any(p.name == name or p.name.startswith(name + ".") for p in (repo_path / module_file).parent.iterdir())
    except OSError:
        return True


def _imported_binding(
    module_file: str, dots: int, module: str, name: str, modules: ModuleFiles, symbol_table: SymbolTable, reexports: _ReExports
) -> _Binding:
    """What ``from <dots><module> import name`` in module_file binds."""
    reexports.read |= modules.deciding(module_file, dots, module)
    source = modules.name(module_file, dots, module)
    source_file = modules.files.get(source)
    if source_file is None:
        return True  # outside the index: bound to something not followed here
    node = symbol_table.get(f"{source}:{name}")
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
