"""Resolve Python imports into IMPORTS edges with confidence scoring.

Pipeline stage: takes a KnowledgeGraph with File + symbol nodes and a SymbolTable,
resolves import statements to target nodes, and creates IMPORTS edges with
ExternalModule placeholder nodes for third-party/stdlib imports.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable

logger = logging.getLogger(__name__)

PY_LANGUAGE = Language(tree_sitter_python.language())


@dataclass
class RawImport:
    """A single import extracted from a Python file."""

    source_file: str  # file path of the importing file
    module_path: str  # dotted module path (e.g., "myapp.services.auth.session")
    imported_names: list[tuple[str, str | None]]  # (name, alias) pairs; alias is None if no alias
    import_style: str  # "import", "from_import", or "relative"
    is_relative: bool  # True if starts with dots
    dot_count: int  # Number of leading dots (0 for absolute)
    is_star: bool  # True if "from X import *"
    line: int  # Source line number


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def resolve_imports(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    repo_path: Path,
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
    suffix_index = _build_suffix_index(file_index)
    root_packages = _build_root_packages(graph)

    # Pass 1b: extract raw imports from all files
    all_imports: list[RawImport] = []
    for node in graph.nodes():
        if node.kind != NodeKind.FILE or not node.file_path.endswith(".py"):
            continue
        imports = _extract_imports_from_file(node.file_path, repo_path)
        all_imports.extend(imports)

    # Pass 2: resolve each import
    external_modules: dict[str, Node] = {}
    for imp in all_imports:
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
        )
        for edge in edges:
            graph.add_edge(edge)

    return graph


# ---------------------------------------------------------------------------
# Index builders
# ---------------------------------------------------------------------------


def _build_file_index(graph: KnowledgeGraph) -> dict[str, str]:
    """Build module_path -> file_path index from File nodes.

    'myapp.services.auth.session' -> 'myapp/services/auth/session.py'
    'core.knowledge' -> 'core/knowledge/__init__.py'
    """
    index: dict[str, str] = {}
    for node in graph.nodes():
        if node.kind != NodeKind.FILE or not node.file_path.endswith(".py"):
            continue
        module_path = _file_to_module(node.file_path)
        # Package __init__.py takes precedence over sibling module with same name
        if module_path not in index or node.file_path.endswith("__init__.py"):
            index[module_path] = node.file_path
    return index


def _build_suffix_index(file_index: dict[str, str]) -> dict[str, list[str]]:
    """Build base_name -> [full_module_path, ...] for suffix matching.

    Enables resolving bare imports like 'import utils' when multiple
    files named utils.py exist at different paths.
    """
    suffix_idx: dict[str, list[str]] = {}
    for module_path in file_index:
        base = module_path.rsplit(".", 1)[-1]
        suffix_idx.setdefault(base, []).append(module_path)
    return suffix_idx


def _build_root_packages(graph: KnowledgeGraph) -> set[str]:
    """Build set of root-level package names that exist in the repo."""
    roots: set[str] = set()
    for node in graph.nodes():
        if node.kind == NodeKind.FOLDER:
            parts = node.file_path.split("/")
            if len(parts) == 1:
                roots.add(parts[0])
    # Also add top-level Python files as root modules
    for node in graph.nodes():
        if node.kind == NodeKind.FILE and "/" not in node.file_path and node.file_path.endswith(".py"):
            roots.add(node.file_path.removesuffix(".py"))
    return roots


# ---------------------------------------------------------------------------
# Path utilities
# ---------------------------------------------------------------------------


def _file_to_module(file_path: str) -> str:
    """Convert file path to Python module path."""
    p = file_path.removesuffix(".py")
    if p.endswith("/__init__"):
        p = p.removesuffix("/__init__")
    return p.replace("/", ".")


def _module_to_file_candidates(module_path: str) -> list[str]:
    """Convert dotted module path to candidate file paths."""
    base = module_path.replace(".", "/")
    return [f"{base}.py", f"{base}/__init__.py"]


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
# Import extraction (tree-sitter)
# ---------------------------------------------------------------------------


def _extract_imports_from_file(file_path: str, repo_path: Path) -> list[RawImport]:
    """Extract all import statements from a Python file via tree-sitter."""
    try:
        source = (repo_path / file_path).read_bytes()
    except OSError:
        return []

    parser = Parser(PY_LANGUAGE)
    tree = parser.parse(source)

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

    # Tier 2: re-export chain following
    target_file = _resolve_module_path(resolved_module, file_index)
    if target_file and target_file.endswith("__init__.py"):
        reexport_node = _follow_reexport(name, resolved_module, file_index, symbol_table, repo_path)
        if reexport_node:
            return Edge(
                source_id=source_node_id,
                target_id=reexport_node.id,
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

    # Tier 3: suffix matching in symbol table (ambiguous)
    for qname, node in symbol_table.items():
        if qname.endswith(f":{name}"):
            return Edge(
                source_id=source_node_id,
                target_id=node.id,
                type=EdgeType.IMPORTS,
                confidence=0.5,
                metadata={
                    "import_style": import_style,
                    "import_path": imp.module_path if imp.module_path else resolved_module,
                    "is_reexport": False,
                    "alias": alias,
                },
            )

    # Fallback: if module resolves to a file, point to the File node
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
            },
        )

    logger.debug("Unresolvable name '%s' from '%s' in %s", name, resolved_module, imp.source_file)
    return None


# ---------------------------------------------------------------------------
# Relative import resolution
# ---------------------------------------------------------------------------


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
    tree = parser.parse(source)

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
    # Multiple candidates: pick nearest by directory distance
    best = min(candidates, key=lambda c: _directory_distance(importing_file, c.replace(".", "/")))
    return best, 0.5
