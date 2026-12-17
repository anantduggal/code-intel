"""Resolve Python imports into IMPORTS edges with confidence scoring.

Pipeline stage: takes a KnowledgeGraph with File + symbol nodes and a SymbolTable,
resolves import statements to target nodes, and creates IMPORTS edges with
ExternalModule placeholder nodes for third-party/stdlib imports.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.module_scope import ModuleScope, read_module_scope
from pipeline.parse_cache import cached_parse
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
    file being resolved."""

    names: ReExportMap
    reads: dict[str, frozenset[str]]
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


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def resolve_imports(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    repo_path: Path,
    changed_files: set[str] | None = None,
) -> KnowledgeGraph:
    """Resolve imports across all Python files and add IMPORTS edges.

    Two-pass architecture:
    1. Build file index + root package set, extract raw imports from all files
    2. Resolve each import to a target node, create IMPORTS edges

    Args:
        graph: KnowledgeGraph with File/Folder + symbol nodes from Phases 2-3.
        symbol_table: SymbolTable mapping qualified_name -> Node from Phase 3.
        repo_path: Absolute path to the repository root.

    Returns:
        The same KnowledgeGraph enriched with IMPORTS edges and ExternalModule nodes.
    """
    # Pass 1: build indexes
    file_index = _build_file_index(graph)
    suffix_index = _build_suffix_index(file_index, _first_paths(graph))
    root_packages = _build_root_packages(graph)
    source_root_packages = _build_source_root_packages(file_index, root_packages)

    # Pass 1a: build re-export map (replaces per-import _follow_reexport I/O)
    reexport_map = _build_reexport_map(graph, file_index, symbol_table, repo_path)
    logger.info(
        "ReExportMap: %d packages with %d total re-exports",
        len(reexport_map),
        sum(len(v) for v in reexport_map.values()),
    )
    reexports = _ReExports(reexport_map, _package_reads(file_index, repo_path))

    # Pass 1b: extract raw imports from all files
    # Prefer pre-cached metadata from parser (no file re-read); fall back to disk
    all_imports: list[RawImport] = []
    sources: dict[str, set[str]] = {}  # file -> the __init__.py files its imports were looked up in
    cache_hits = 0
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.file_path.endswith(".py"):
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        if node.metadata:
            node.metadata.pop("unbound_imports", None)  # this resolution finds them again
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
    for imp in sorted(all_imports, key=lambda i: i.deferred):
        if imp.is_star:
            continue
        edges = _resolve_import(
            imp,
            file_index,
            suffix_index,
            symbol_table,
            root_packages,
            external_modules,
            graph,
            repo_path,
            reexports,
            source_root_packages,
        )
        sources[imp.source_file] |= reexports.take()
        for edge in edges:
            if edge.metadata.pop("unbound", False):
                _record_unbound(graph, edge, imp)
            pair = (edge.source_id, edge.target_id, edge.metadata.get("alias"))
            if imp.deferred:
                if pair in module_scope_pairs:
                    continue
                edge.metadata["deferred"] = True
            else:
                module_scope_pairs.add(pair)
            graph.add_edge(edge)
    _keep_import_sources(graph, sources)

    return graph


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


# ---------------------------------------------------------------------------
# ReExportMap builder
# ---------------------------------------------------------------------------


def _build_reexport_map(
    graph: KnowledgeGraph,
    file_index: dict[str, str],
    symbol_table: SymbolTable,
    repo_path: Path,
) -> ReExportMap:
    """Pre-compute a map of re-exported names from __init__.py files.

    Multi-pass fixed-point (up to 3 passes, matching _follow_reexport depth=3 limit).
    Each pass resolves exports that depend on packages resolved in previous passes.

    Returns:
        {module_path: {exported_name: resolved_qualified_name}}
    """
    # Collect all __init__.py modules
    init_modules = {mod: fp for mod, fp in file_index.items() if fp.endswith("__init__.py")}

    reexport_map: ReExportMap = {}
    unresolved_modules = set(init_modules.keys())

    for _ in range(3):
        progress = False
        still_unresolved: set[str] = set()

        for module_path in unresolved_modules:
            file_path = init_modules[module_path]
            exports = _parse_init_exports(
                file_path, module_path, file_index, symbol_table, reexport_map, repo_path, _MODULE_PARSER
            )
            if exports:
                if module_path in reexport_map:
                    # Merge new exports into existing
                    prev_count = len(reexport_map[module_path])
                    reexport_map[module_path].update(exports)
                    if len(reexport_map[module_path]) > prev_count:
                        progress = True
                else:
                    reexport_map[module_path] = exports
                    progress = True
            else:
                still_unresolved.add(module_path)

        unresolved_modules = still_unresolved
        if not progress:
            break  # Fixed point reached

    return reexport_map


def _parse_init_exports(
    file_path: str,
    module_path: str,
    file_index: dict[str, str],
    symbol_table: SymbolTable,
    existing_map: ReExportMap,
    repo_path: Path,
    parser: Parser,
) -> dict[str, str] | None:
    """Parse an __init__.py and resolve its re-exported names.

    For each `from X import Y` statement, tries to resolve Y via:
    1. Direct symbol_table lookup (module:name)
    2. Existing reexport_map lookup (for multi-hop chains)

    Returns:
        {name: qualified_name} or None if nothing resolved.
    """
    exports: dict[str, str] = {}
    for resolved, raw in _init_from_imports(file_path, repo_path, parser):
        for name, _alias in raw.imported_names:
            # Try direct symbol table lookup
            candidate = f"{resolved}:{name}"
            target = symbol_table.get(candidate)
            if target and target.qualified_name:
                exports[name] = target.qualified_name
                continue

            # Try multi-hop via existing map
            if resolved in existing_map and name in existing_map[resolved]:
                exports[name] = existing_map[resolved][name]

    return exports if exports else None


def _init_from_imports(file_path: str, repo_path: Path, parser: Parser) -> list[tuple[str, RawImport]]:
    """The top-level ``from X import ...`` statements of an ``__init__.py``, each with X as an absolute module; none
    for a file that cannot be read or parsed whole."""
    try:
        source = (repo_path / file_path).read_bytes()
    except OSError:
        return []
    tree = cached_parse(parser, source)
    if tree.root_node.has_error:
        return []
    found: list[tuple[str, RawImport]] = []
    for child in tree.root_node.children:
        raw = _parse_import_from_statement(child, file_path) if child.type == "import_from_statement" else None
        if raw is not None:
            module = raw.module_path
            if raw.is_relative:
                module = _resolve_relative_import(file_path, raw.dot_count, raw.module_path or None)
            found.append((module, raw))
    return found


def _package_reads(file_index: dict[str, str], repo_path: Path) -> dict[str, frozenset[str]]:
    """Per package, the ``__init__.py`` files a lookup of a name it re-exports can read: its own, and those of the
    packages it imports from, transitively. Whether a hop resolves or not, its file decided the lookup."""
    packages = {mod: fp for mod, fp in file_index.items() if fp.endswith("__init__.py")}
    imports_from = {
        mod: {resolved for resolved, _ in _init_from_imports(fp, repo_path, _MODULE_PARSER)} & packages.keys()
        for mod, fp in packages.items()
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
        reads[package] = frozenset(packages[mod] for mod in seen)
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
    file_index: dict[str, str],
    suffix_index: dict[str, list[str]],
    symbol_table: SymbolTable,
    root_packages: set[str],
    external_modules: dict[str, Node],
    graph: KnowledgeGraph,
    repo_path: Path,
    reexports: _ReExports,
    source_root_packages: dict[str, str] | None = None,
) -> list[Edge]:
    """Resolve a single RawImport into IMPORTS edges."""
    edges: list[Edge] = []
    source_node_id = f"{imp.source_file}:{Path(imp.source_file).name}:File"

    # Resolve relative imports to absolute module path
    resolved_module = imp.module_path
    import_style = imp.import_style
    if imp.is_relative:
        resolved_module = _resolve_relative_import(imp.source_file, imp.dot_count, imp.module_path or None)
        import_style = "relative"

    # Determine if this is an internal or external import
    root_pkg = resolved_module.split(".")[0] if resolved_module else ""
    if source_root_packages and root_pkg not in root_packages and root_pkg in source_root_packages:
        # src layout: ``shop.tax`` lives at src/shop/tax.py, indexed as ``src.shop.tax``
        resolved_module = f"{source_root_packages[root_pkg]}.{resolved_module}"
        root_pkg = source_root_packages[root_pkg]
    is_internal = root_pkg in root_packages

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
            file_index,
            suffix_index,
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
    file_index: dict[str, str],
    suffix_index: dict[str, list[str]],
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

    # Tier 2: re-export via pre-computed map (replaces per-import _follow_reexport I/O)
    target_file = _resolve_module_path(resolved_module, file_index)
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
    sub_file = _resolve_module_path(submodule_path, file_index)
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
    bound = _module_binding(name, target_file, file_index, symbol_table, repo_path, 0, reexports.read) if target_file else True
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


_MAX_BINDING_HOPS = 5
# Names every module has without binding them.
_MODULE_ATTRIBUTES = frozenset({
    "__doc__", "__name__", "__file__", "__package__", "__spec__", "__loader__", "__path__", "__builtins__", "__dict__",
    "__cached__", "__annotations__",
})


def _module_binding(
    name: str, module_file: str, file_index: dict[str, str], symbol_table: SymbolTable, repo_path: Path, hops: int,
    read: set[str],
) -> Node | bool:
    """What ``from <module_file> import name`` binds, the name having no node there: the definition the module's own
    imports lead to (a Node); True when the module binds it otherwise (an assignment, ``import x``) or that can't be
    told (unparsable, a star import from outside the index, a module that binds names dynamically: ``__getattr__``,
    ``globals()``); False when the module does not bind it. Every module it reads joins *read*: the importer's import
    sources, so a refresh resolves the importer again when one of them changes where the name comes from."""
    read.add(module_file)
    scope = read_module_scope(repo_path / module_file)
    if scope is None or hops >= _MAX_BINDING_HOPS:
        return True
    if name in scope.imports:
        dots, module, original = scope.imports[name]
        return _imported_binding(module_file, dots, module, original, file_index, symbol_table, repo_path, hops, read)
    if name in scope.names or name in _MODULE_ATTRIBUTES or _maybe_submodule(name, module_file, repo_path):
        return True
    found = _star_binding(name, module_file, scope, file_index, symbol_table, repo_path, hops, read)
    return found if found is not False else _stub_binds(name, module_file, repo_path)


def _star_binding(
    name: str, module_file: str, scope: ModuleScope, file_index: dict[str, str], symbol_table: SymbolTable,
    repo_path: Path, hops: int, read: set[str],
) -> Node | bool:
    """The last star import that binds the name wins; one that may bind it, or a dynamic module, leaves it bound."""
    maybe = scope.dynamic
    for dots, module in reversed(scope.stars):
        found = _imported_binding(module_file, dots, module, name, file_index, symbol_table, repo_path, hops, read)
        if isinstance(found, Node):
            return found
        maybe = maybe or found
    return maybe


def _stub_binds(name: str, module_file: str, repo_path: Path) -> bool:
    """A ``.pyi`` stub next to the module may declare what the module makes at run time (generated gRPC stubs:
    ``AgentRpcAsyncStub`` only in ``agent_worker_pb2_grpc.pyi``), and type checkers read the stub."""
    stub = read_module_scope((repo_path / module_file).with_suffix(".pyi"))
    return stub is not None and (name in stub.names or name in stub.imports or bool(stub.stars) or stub.dynamic)


def _maybe_submodule(name: str, module_file: str, repo_path: Path) -> bool:
    """A package can import a submodule the index does not hold: a compiled extension (``_np_utils.*.so``, its
    ``.pyx``/``.c`` source), a folder without ``__init__.py``."""
    if not module_file.endswith("__init__.py"):
        return False
    try:
        return any(p.name == name or p.name.startswith(name + ".") for p in (repo_path / module_file).parent.iterdir())
    except OSError:
        return True


def _imported_binding(
    module_file: str, dots: int, module: str, name: str, file_index: dict[str, str], symbol_table: SymbolTable,
    repo_path: Path, hops: int, read: set[str],
) -> Node | bool:
    """What ``from <dots><module> import name`` in module_file binds."""
    source = _resolve_relative_import(module_file, dots, module or None) if dots else module
    source_file = file_index.get(source)
    if source_file is None:
        return True  # outside the index (another package, a src layout): bound to something not followed here
    node = symbol_table.get(f"{source}:{name}")
    if node is not None:
        return node
    if f"{source}.{name}" in file_index:
        return True  # a submodule
    return _module_binding(name, source_file, file_index, symbol_table, repo_path, hops + 1, read)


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
# Re-export chain following
# ---------------------------------------------------------------------------


def _follow_reexport(
    symbol_name: str,
    package_module: str,
    file_index: dict[str, str],
    symbol_table: SymbolTable,
    repo_path: Path,
    visited: set[str] | None = None,
    depth: int = 0,
) -> Node | None:
    """Follow __init__.py re-export chains up to 3 hops with cycle detection."""
    if depth >= 3:
        return None

    file_path = file_index.get(package_module)
    if not file_path or not file_path.endswith("__init__.py"):
        return None

    if visited is None:
        visited = set()
    if file_path in visited:
        logger.debug("Cycle detected in re-export chain at %s", file_path)
        return None
    visited.add(file_path)

    try:
        source = (repo_path / file_path).read_bytes()
    except OSError:
        return None

    parser = Parser(PY_LANGUAGE)
    tree = cached_parse(parser, source)

    for child in tree.root_node.children:
        if child.type != "import_from_statement":
            continue

        raw = _parse_import_from_statement(child, file_path)
        if raw is None:
            continue

        # Check if this import re-exports the symbol we're looking for
        for name, _alias in raw.imported_names:
            if name != symbol_name:
                continue

            # Resolve the import source
            if raw.is_relative:
                resolved = _resolve_relative_import(file_path, raw.dot_count, raw.module_path or None)
            else:
                resolved = raw.module_path

            # Try direct symbol table lookup
            candidate = f"{resolved}:{symbol_name}"
            target = symbol_table.get(candidate)
            if target:
                return target

            # Recurse into the resolved module if it's a package
            result = _follow_reexport(symbol_name, resolved, file_index, symbol_table, repo_path, visited, depth + 1)
            if result:
                return result

    return None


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
