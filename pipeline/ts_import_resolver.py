"""Resolve TypeScript imports into graph edges with confidence scoring.

Two-pass architecture:
1. Build workspace index (pnpm packages), per-package tsconfig indexes, SuffixIndex
2. Resolve each File node's import metadata to edges

Pipeline stage: takes a KnowledgeGraph with File + symbol nodes and a SymbolTable,
resolves TS import specifiers to target files, and returns resolution results.
Edge creation is handled by Plan 02; this module provides the resolution infrastructure.
"""

from __future__ import annotations

import glob as globmod
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import _TS_EXTENSIONS

logger = logging.getLogger(__name__)

# TypeScript module resolution probe order
_TS_PROBE_EXTENSIONS = [
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
    "/index.ts", "/index.tsx", "/index.js", "/index.jsx", "/index.mjs",
]  # fmt: skip
# An ES-module specifier names the emitted file (``./cart.js``); in a TS project that is the ``.ts`` source.
_EMITTED_TO_SOURCE = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}

# Packages where lib/ is build output (not source). Subpath imports
# referencing lib/ should be mapped to src/ equivalent.
_LIB_IS_BUILD_OUTPUT = frozenset({"tools", "ui-kit", "canvas-kit", "caption", "theme"})


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class TsconfigPaths:
    """Resolved path alias configuration for a single package."""

    package_name: str  # e.g., "app"
    package_dir: str  # e.g., "packages/app"
    base_url: str  # e.g., "./" (relative to package root)
    paths: dict[str, list[str]]  # e.g., {"@/*": ["src/*"]}
    source_root: str  # e.g., "src" (derived from paths or include)


@dataclass
class ResolvedImport:
    """Result of resolving a single import specifier."""

    target_file: str  # frontend/ prefixed path
    symbol_name: str
    confidence: float  # 0.95 (direct), 0.75 (re-export chain), 0.50 (fuzzy)
    is_type_only: bool
    resolution_method: str  # For diagnostics: "path_alias", "relative", "cross_package", etc.


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# frontend root -> (package index, tsconfigs) of the last resolve_ts_imports run, handed to the call tracer of the
# same build (pipeline.languages.ts_calls pops it and clears it), so neither is loaded twice.
LOADED: dict[Path, tuple[dict[str, str], dict]] = {}


def resolve_ts_imports(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    frontend_root: Path,
    changed_files: set[str] | None = None,
) -> KnowledgeGraph:
    """Resolve TS imports and create IMPORTS/CALLS/USES_TYPE edges.

    Three-pass architecture:
    1. Build workspace index (pnpm packages), per-package tsconfig indexes, SuffixIndex
    2. Resolve each File node's import metadata to edges
    3. Patch ``__unresolved__`` targets from Phase 37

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

    # Pass 1: Build indexes
    workspace = _build_workspace_index(frontend_root)
    tsconfigs = _load_tsconfigs(frontend_root, workspace)
    LOADED[frontend_root.resolve()] = (workspace, tsconfigs)  # for the call tracer, which runs next
    suffix_index = _build_suffix_index(graph)

    logger.info(
        "TS import resolver initialized: %d packages, %d tsconfigs, %d suffix entries",
        len(workspace),
        len(tsconfigs),
        len(suffix_index),
    )

    # Pass 2: Resolve imports and create edges
    edges_created = 0
    imports_seen: set[tuple[str, str]] = set()  # deduplicate File->File IMPORTS edges

    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.file_path.startswith("frontend/"):
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        if not node.metadata or "imports" not in node.metadata:
            continue

        # Determine which package this file belongs to for tsconfig lookup
        tsconfig = _find_tsconfig_for_file(node.file_path, tsconfigs)

        for import_entry in node.metadata["imports"]:
            specifier = import_entry["source"]
            import_level_type_only = import_entry.get("type_only", False)

            # Skip third-party imports entirely
            if _is_third_party(specifier, workspace):
                continue

            # Resolve the import specifier to a target file
            target_file, confidence, resolution_method = _resolve_import_specifier(
                specifier, node.file_path, tsconfig, workspace, suffix_index, graph, frontend_root,
            )
            if target_file is None:
                continue

            # Create file-level IMPORTS edge (deduplicated)
            source_file_id = f"{node.file_path}:{Path(node.file_path).name}:File"
            target_file_id = f"{target_file}:{Path(target_file).name}:File"
            imports_key = (source_file_id, target_file_id)
            if imports_key not in imports_seen:
                imports_seen.add(imports_key)
                graph.add_edge(Edge(
                    source_id=source_file_id,
                    target_id=target_file_id,
                    type=EdgeType.IMPORTS,
                    confidence=confidence,
                    metadata={"resolution_method": resolution_method, "source_specifier": specifier},
                ))
                edges_created += 1

            # Create symbol-level edges for each specifier
            for spec in import_entry.get("specifiers", []):
                spec_name = spec["name"]
                is_type = spec.get("type_only", False) or import_level_type_only

                # Look up target symbol in the graph
                target_sym_id = _find_symbol_in_file(spec_name, target_file, graph)
                if target_sym_id is None:
                    continue

                # Determine edge type
                edge_type = EdgeType.USES_TYPE if is_type else EdgeType.CALLS

                # Source: the importing File node (we don't know which specific symbol context)
                graph.add_edge(Edge(
                    source_id=source_file_id,
                    target_id=target_sym_id,
                    type=edge_type,
                    confidence=confidence,
                    metadata={
                        "import_style": "named",
                        "resolution_method": resolution_method,
                        "source_specifier": specifier,
                        **({"resolution_tier": "import_resolved"} if edge_type == EdgeType.CALLS else {}),
                    },
                ))
                edges_created += 1

    logger.info("TS import resolver created %d edges", edges_created)

    # Pass 3: Patch __unresolved__ targets
    resolved_count, total_count = _patch_unresolved_targets(graph, suffix_index)
    if total_count > 0:
        pct = (resolved_count / total_count) * 100
        logger.info("Resolved %d of %d unresolved targets (%.0f%%)", resolved_count, total_count, pct)

    return graph


# ---------------------------------------------------------------------------
# Index builders (Pass 1)
# ---------------------------------------------------------------------------


def _build_workspace_index(frontend_root: Path) -> dict[str, str]:
    """Read pnpm-workspace.yaml and map @frontend/<name> -> packages/<name>/.

    Returns:
        Dict mapping scope-prefixed package names to relative package directories.
        E.g., ``{"@frontend/app": "packages/app", "@frontend/core": "packages/core"}``.
    """
    workspace_file = frontend_root / "pnpm-workspace.yaml"
    if not workspace_file.exists():
        logger.warning("pnpm-workspace.yaml not found at %s", frontend_root)
        return {}

    with open(workspace_file) as f:
        ws = yaml.safe_load(f)

    globs = ws.get("packages", [])
    index: dict[str, str] = {}

    for pattern in globs:
        matches = sorted(globmod.glob(str(frontend_root / pattern)))
        for m in matches:
            pkg_dir = Path(m)
            if not pkg_dir.is_dir():
                continue
            pkg_json = pkg_dir / "package.json"
            if not pkg_json.exists():
                continue
            try:
                pkg_data = json.loads(pkg_json.read_text())
                pkg_name = pkg_data.get("name", "")
            except (json.JSONDecodeError, OSError):
                continue
            if pkg_name:
                rel_dir = str(pkg_dir.relative_to(frontend_root))
                index[pkg_name] = rel_dir

    return index


def strip_jsonc(raw: str) -> str:
    """JSONC to JSON: drop ``//`` and ``/* */`` comments, then trailing commas, never inside a string (a
    ``"$schema": "https://..."`` line is not a comment)."""
    return _scan_jsonc(_scan_jsonc(raw, comments=True), comments=False)


def _scan_jsonc(raw: str, comments: bool) -> str:
    out: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch == '"':
            j = i + 1
            while j < n and raw[j] != '"':
                j += 2 if raw[j] == "\\" else 1
            out.append(raw[i:j + 1])
            i = j + 1
        elif comments and raw.startswith("//", i):
            j = raw.find("\n", i)
            i = n if j < 0 else j
        elif comments and raw.startswith("/*", i):
            j = raw.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif not comments and ch == ",":
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if not (j < n and raw[j] in "}]"):
                out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _read_tsconfig(tsconfig_file: Path, depth: int = 0) -> dict | None:
    """A tsconfig as a dict, with ``extends`` (relative paths, one or a list) merged under it: compilerOptions
    keys of the file win over its bases'."""
    try:
        raw = tsconfig_file.read_text()
    except OSError:
        return None
    try:
        data = json.loads(strip_jsonc(raw))
    except json.JSONDecodeError:
        logger.warning("Failed to parse tsconfig at %s", tsconfig_file)
        return None
    if not isinstance(data, dict):
        return None
    bases = data.get("extends")
    if bases and depth < 8:
        merged: dict = {}
        for base in [bases] if isinstance(bases, str) else list(bases):
            if not isinstance(base, str) or not base.startswith("."):
                continue  # a package (e.g. "@tsconfig/node18") is not read from node_modules
            path = (tsconfig_file.parent / base).resolve()
            if path.is_dir():
                path = path / "tsconfig.json"
            elif not path.suffix:
                path = path.with_suffix(".json")
            parent = _read_tsconfig(path, depth + 1)
            if parent:
                merged.update(parent.get("compilerOptions", {}))
        merged.update(data.get("compilerOptions", {}))
        data = {**data, "compilerOptions": merged}
    return data


def _load_tsconfig(tsconfig_file: Path) -> TsconfigPaths | None:
    """Load and parse a single tsconfig.json file with JSONC comment stripping.

    Handles ``//`` line comments and trailing commas before ``}`` or ``]``.
    """
    if not tsconfig_file.exists():
        return None

    tsconfig = _read_tsconfig(tsconfig_file)
    if tsconfig is None:
        return None

    compiler_opts = tsconfig.get("compilerOptions", {})
    base_url = compiler_opts.get("baseUrl", "./")
    paths = compiler_opts.get("paths", {})

    # Derive source root from @/* mapping
    source_root = "src"  # default
    at_mapping = paths.get("@/*", [])
    if at_mapping:
        source_root = at_mapping[0].rstrip("/*").rstrip("/")
    elif compiler_opts.get("rootDir") and compiler_opts["rootDir"] not in (".", "./"):
        source_root = compiler_opts["rootDir"]

    pkg_dir = tsconfig_file.parent
    pkg_name = pkg_dir.name

    return TsconfigPaths(
        package_name=pkg_name,
        package_dir=str(pkg_dir.parent.name + "/" + pkg_name)
        if pkg_dir.parent.name == "packages"
        else str(pkg_dir),
        base_url=base_url,
        paths=paths,
        source_root=source_root,
    )


def _load_tsconfigs(frontend_root: Path, workspace: dict[str, str]) -> dict[str, TsconfigPaths]:
    """Load tsconfig.json for each package in the workspace.

    Returns:
        Dict mapping package short name to TsconfigPaths.
    """
    tsconfigs: dict[str, TsconfigPaths] = {}
    for pkg_scope_name, pkg_rel_dir in workspace.items():
        pkg_short = pkg_scope_name.split("/")[-1]
        tsconfig_file = frontend_root / pkg_rel_dir / "tsconfig.json"
        result = _load_tsconfig(tsconfig_file)
        if result:
            # Fix package_dir to use the actual relative path from workspace
            result.package_dir = pkg_rel_dir
            tsconfigs[pkg_short] = result
    return tsconfigs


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


# ---------------------------------------------------------------------------
# Resolution functions (Pass 2)
# ---------------------------------------------------------------------------


def _probe_ts_file(base_path: str, graph: KnowledgeGraph) -> str | None:
    """Probe for a TypeScript file with extension fallbacks.

    Given a base path (without extension), tries ``.ts``, ``.tsx``,
    ``/index.ts``, ``/index.tsx`` in order. Returns the first match
    that exists as a File node in the graph, or None.
    """
    def exists(candidate: str) -> bool:
        return graph.get_node(f"{candidate}:{Path(candidate).name}:File") is not None

    suffix = Path(base_path).suffix
    if suffix in _TS_EXTENSIONS and exists(base_path):  # explicit extension: ./cart.js
        return base_path
    for src_ext in _EMITTED_TO_SOURCE.get(suffix, ()):  # ./cart.js -> ./cart.ts
        candidate = base_path[: -len(suffix)] + src_ext
        if exists(candidate):
            return candidate
    for ext in _TS_PROBE_EXTENSIONS:
        candidate = base_path + ext
        if exists(candidate):
            return candidate
    return None


def _resolve_path_alias(
    specifier: str,
    importing_file: str,
    tsconfig: TsconfigPaths,
    graph: KnowledgeGraph,
) -> str | None:
    """Resolve a path alias like ``@/components/Foo`` to a real file path.

    Matches the specifier against tsconfig ``paths`` patterns, substitutes
    the replacement, and probes for the file with TS extension fallbacks.
    """
    for pattern, replacements in tsconfig.paths.items():
        # Convert pattern to prefix: "@/*" -> "@/"
        prefix = pattern.replace("*", "")
        if not specifier.startswith(prefix):
            continue
        suffix = specifier[len(prefix):]
        for replacement in replacements:
            real_prefix = replacement.replace("*", "")
            candidate = f"frontend/{tsconfig.package_dir}/{real_prefix}{suffix}"
            # Try exact match first (specifier might include extension)
            exact_id = f"{candidate}:{Path(candidate).name}:File"
            if graph.get_node(exact_id):
                return candidate
            # Probe with extensions
            resolved = _probe_ts_file(candidate, graph)
            if resolved:
                return resolved
    return None


def _resolve_relative(
    specifier: str,
    importing_file: str,
    graph: KnowledgeGraph,
) -> str | None:
    """Resolve a relative import (``./foo``, ``../bar``) to a file path.

    Resolves relative to the importing file's directory, then probes
    for the file with TS extension fallbacks.
    """
    if not specifier.startswith("."):
        return None

    # Get the directory of the importing file
    import_dir = str(Path(importing_file).parent)
    # Resolve the relative path
    resolved = str(Path(import_dir) / specifier)
    # For ../ paths, manually resolve relative to import_dir
    if ".." in specifier:
        parts = import_dir.split("/")
        spec_parts = specifier.split("/")
        for part in spec_parts:
            if part == "..":
                if parts:
                    parts.pop()
            elif part != ".":
                parts.append(part)
        resolved = "/".join(parts)

    # Try exact match
    exact_id = f"{resolved}:{Path(resolved).name}:File"
    if graph.get_node(exact_id):
        return resolved

    # Probe with extensions
    return _probe_ts_file(resolved, graph)


def _resolve_cross_package(
    specifier: str,
    workspace: dict[str, str],
    export_index: dict[str, dict[str, str]],
    suffix_index: dict[str, list[str]],
    graph: KnowledgeGraph,
) -> tuple[str | None, float]:
    """Resolve cross-package import (@frontend/*).

    Handles both bare package imports (``@frontend/design-system``) and
    subpath imports (``@frontend/tools/lib/logger``).

    Returns:
        Tuple of (resolved file path or None, confidence score).
    """
    # Find matching package (longest match wins)
    matched_pkg: str | None = None
    matched_dir: str | None = None
    for pkg_name, pkg_dir in workspace.items():
        if specifier == pkg_name or specifier.startswith(pkg_name + "/"):
            if matched_pkg is None or len(pkg_name) > len(matched_pkg):
                matched_pkg = pkg_name
                matched_dir = pkg_dir

    if not matched_pkg or not matched_dir:
        return None, 0.0

    subpath = specifier[len(matched_pkg):].lstrip("/")

    if not subpath:
        # Bare package import: resolve via entry point (index.ts or src/index.ts)
        entry = _resolve_package_entry(matched_dir, graph)
        return entry, 0.75 if entry else 0.0

    # Subpath import
    pkg_short = matched_pkg.split("/")[-1]

    # Handle lib/ -> src/ mapping for packages where lib/ is build output
    if subpath.startswith("lib/") and pkg_short in _LIB_IS_BUILD_OUTPUT:
        src_subpath = "src/" + subpath[len("lib/"):]
        candidate = f"frontend/{matched_dir}/{src_subpath}"
        resolved = _probe_ts_file(candidate, graph)
        if resolved:
            return resolved, 0.95

    # Direct subpath resolution
    candidate = f"frontend/{matched_dir}/{subpath}"
    resolved = _probe_ts_file(candidate, graph)
    if resolved:
        return resolved, 0.95

    # Try with src/ prefix
    candidate_src = f"frontend/{matched_dir}/src/{subpath}"
    resolved = _probe_ts_file(candidate_src, graph)
    if resolved:
        return resolved, 0.95

    return None, 0.0


def _resolve_package_entry(pkg_dir: str, graph: KnowledgeGraph) -> str | None:
    """Resolve a package's entry point (index.ts or src/index.ts)."""
    # Try common entry points
    for entry_path in [
        f"frontend/{pkg_dir}/src/index.ts",
        f"frontend/{pkg_dir}/src/index.tsx",
        f"frontend/{pkg_dir}/index.ts",
        f"frontend/{pkg_dir}/index.tsx",
        f"frontend/{pkg_dir}/lib/index.ts",
        f"frontend/{pkg_dir}/src/index.js",
        f"frontend/{pkg_dir}/index.js",
        f"frontend/{pkg_dir}/lib/index.js",
    ]:
        node_id = f"{entry_path}:{Path(entry_path).name}:File"
        if graph.get_node(node_id):
            return entry_path
    return None


def _follow_reexport_chain(
    symbol_name: str,
    entry_file: str,
    frontend_root: Path,
    graph: KnowledgeGraph,
    visited: set[str] | None = None,
    depth: int = 0,
) -> str | None:
    """Walk re-export chain from barrel file to find actual symbol definition.

    Handles:
    - ``export { X } from './path'`` (named re-exports)
    - ``export * from './path'`` (wildcard re-exports)

    Depth limit: 5 (configurable). Circular detection via visited set.

    Returns:
        The resolved file path containing the symbol definition, or None.
    """
    if depth >= 5:
        return None
    if visited is None:
        visited = set()
    if entry_file in visited:
        return None  # Circular
    visited.add(entry_file)

    # Read the file from disk
    # entry_file has frontend/ prefix, strip it to get relative path
    rel_path = entry_file.removeprefix("frontend/")
    abs_path = frontend_root / rel_path
    if not abs_path.exists():
        return None

    try:
        source = abs_path.read_text()
    except OSError:
        return None

    # Parse re-export statements using tree-sitter
    reexports = _parse_reexports(source)

    for reexport in reexports:
        names = reexport["names"]  # list of exported names, or ["*"] for wildcard
        source_path = reexport["source"]  # relative path like './components/button'

        # Check if this re-export covers our symbol
        is_match = symbol_name in names or "*" in names
        if not is_match:
            continue

        # Resolve the relative source path
        entry_dir = str(Path(entry_file).parent)
        resolved_source = str(Path(entry_dir) / source_path)

        # Probe for the file
        resolved_file = _probe_ts_file(resolved_source, graph)
        if not resolved_file:
            # Try index.ts inside the directory
            resolved_file = _probe_ts_file(resolved_source, graph)
            if not resolved_file:
                continue

        # For wildcard exports, recursively check if the target file
        # defines or re-exports the symbol
        # Check if resolved file was already visited BEFORE recursion
        # (indicates a true circular reference)
        was_visited = resolved_file in visited

        # Recurse into the resolved file to check for further re-exports
        result = _follow_reexport_chain(
            symbol_name, resolved_file, frontend_root, graph, visited, depth + 1
        )
        if result:
            return result

        # Recursion returned None. If the file was already visited before
        # we recursed, this is a circular reference -- skip.
        if was_visited:
            continue

        # The target file has no further re-exports for this symbol.
        # Check if the target file itself DEFINES the symbol (not just re-exports it).
        # If the file has re-export statements for this symbol, it's a barrel file
        # whose re-export target doesn't define it either -- skip.
        target_rel = resolved_file.removeprefix("frontend/")
        target_abs = frontend_root / target_rel
        if target_abs.exists():
            try:
                target_source = target_abs.read_text()
                target_reexports = _parse_reexports(target_source)
                # If the target file re-exports this symbol (or wildcard), it's not
                # a definition site -- the chain failed to resolve further.
                target_reexports_symbol = any(
                    symbol_name in r["names"] or "*" in r["names"] for r in target_reexports
                )
                if target_reexports_symbol:
                    continue  # Target is a barrel, not a definition
            except OSError:
                pass

        # The target file contains the definition
        if "*" in names:
            if Path(resolved_file).stem == symbol_name:
                return resolved_file
        else:
            return resolved_file

    return None


def _parse_reexports(source: str) -> list[dict[str, list[str] | str]]:
    """Parse re-export statements from TypeScript source using tree-sitter.

    Returns list of dicts with:
    - ``names``: list of exported symbol names, or ``["*"]`` for wildcard
    - ``source``: the module specifier string (e.g., ``./Button``)
    """
    try:
        import tree_sitter_typescript
        from tree_sitter import Language, Parser

        TSX_LANGUAGE = Language(tree_sitter_typescript.language_tsx())
    except ImportError:
        # Fallback to regex if tree-sitter not available
        return _parse_reexports_regex(source)

    parser = Parser(TSX_LANGUAGE)
    tree = parser.parse(source.encode("utf-8"))

    reexports: list[dict[str, list[str] | str]] = []

    for child in tree.root_node.children:
        if child.type != "export_statement":
            continue

        source_node = child.child_by_field_name("source")
        if source_node is None:
            continue

        # Extract the module specifier (strip quotes)
        source_text = source_node.text.decode("utf-8", errors="replace").strip("'\"")

        # Check for export * from
        has_wildcard = False
        names: list[str] = []
        for sub in child.children:
            if sub.type == "*":
                has_wildcard = True
            elif sub.type == "export_clause":
                for spec in sub.named_children:
                    if spec.type == "export_specifier":
                        name_node = spec.child_by_field_name("name")
                        if name_node:
                            names.append(name_node.text.decode("utf-8", errors="replace"))

        if has_wildcard:
            reexports.append({"names": ["*"], "source": source_text})
        elif names:
            reexports.append({"names": names, "source": source_text})

    return reexports


def _parse_reexports_regex(source: str) -> list[dict[str, list[str] | str]]:
    """Fallback regex-based re-export parser."""
    reexports: list[dict[str, list[str] | str]] = []

    # export * from './path'
    for m in re.finditer(r"export\s+\*\s+from\s+['\"]([^'\"]+)['\"]", source):
        reexports.append({"names": ["*"], "source": m.group(1)})

    # export { A, B } from './path'
    for m in re.finditer(r"export\s*\{([^}]+)\}\s*from\s*['\"]([^'\"]+)['\"]", source):
        names = [n.strip().split(" as ")[0].strip() for n in m.group(1).split(",")]
        reexports.append({"names": names, "source": m.group(2)})

    return reexports


def _is_third_party(specifier: str, workspace: dict[str, str]) -> bool:
    """Return True if the specifier is a third-party (node_modules) import.

    Third-party = doesn't start with ``.``, ``@/``, or any ``@frontend/`` prefix.
    These are node_modules imports -- skip per locked decision.
    """
    # Relative imports are never third-party
    if specifier.startswith("."):
        return False

    # Path alias imports are never third-party
    if specifier.startswith("@/"):
        return False

    # Check if it matches any workspace package
    for pkg_name in workspace:
        if specifier == pkg_name or specifier.startswith(pkg_name + "/"):
            return False

    return True


def _find_tsconfig_for_file(file_path: str, tsconfigs: dict[str, TsconfigPaths]) -> TsconfigPaths | None:
    """Find the tsconfig for the package containing the given file.

    Matches by checking which package directory prefix the file_path falls under.
    """
    # file_path is like "frontend/packages/app/src/foo.ts"
    for _pkg_name, tsconfig in tsconfigs.items():
        pkg_prefix = f"frontend/{tsconfig.package_dir}/"
        if file_path.startswith(pkg_prefix):
            return tsconfig
    return None


def _resolve_import_specifier(
    specifier: str,
    importing_file: str,
    tsconfig: TsconfigPaths | None,
    workspace: dict[str, str],
    suffix_index: dict[str, list[str]],
    graph: KnowledgeGraph,
    frontend_root: Path,
) -> tuple[str | None, float, str]:
    """Resolve an import specifier to a target file path, confidence, and method.

    Tries resolution strategies in order:
    1. Relative import (./foo, ../bar)
    2. Path alias (@/* via tsconfig)
    3. Cross-package (@frontend/*)

    Returns:
        Tuple of (target_file_path, confidence, resolution_method).
        (None, 0.0, "") if unresolvable.
    """
    # 1. Relative imports
    if specifier.startswith("."):
        resolved = _resolve_relative(specifier, importing_file, graph)
        if resolved:
            return resolved, 0.95, "relative"
        return None, 0.0, ""

    # 2. Path alias (@/* via tsconfig)
    if specifier.startswith("@/") and tsconfig:
        resolved = _resolve_path_alias(specifier, importing_file, tsconfig, graph)
        if resolved:
            return resolved, 0.95, "path_alias"
        return None, 0.0, ""

    # 3. Cross-package (@frontend/* or other workspace packages)
    resolved, confidence = _resolve_cross_package(specifier, workspace, {}, suffix_index, graph)
    if resolved:
        return resolved, confidence, "cross_package"

    return None, 0.0, ""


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
    suffix_index: dict[str, list[str]],
) -> tuple[int, int]:
    """Patch ``__unresolved__:{Name}`` edge targets to real node IDs.

    Scans all edges for targets starting with ``__unresolved__:``, extracts
    the symbol name, and looks up matching nodes via the suffix index and
    graph node probing.

    Args:
        graph: The knowledge graph to patch in-place.
        suffix_index: Basename/stem -> file path index.

    Returns:
        Tuple of (resolved_count, total_unresolved_count).
    """
    # Pre-build name index for O(1) fallback lookups (replaces O(n) graph scan)
    name_index = _build_name_index(graph)

    resolved = 0
    total = 0

    for edge in graph._edges:
        if not edge.target_id.startswith("__unresolved__:"):
            continue
        total += 1

        symbol_name = edge.target_id.removeprefix("__unresolved__:")

        # Look up by symbol name in suffix index (stem matches file names)
        # Then probe for symbol node within those files
        resolved_id = _resolve_symbol_by_name(symbol_name, suffix_index, name_index, graph)
        # The TS call tracer re-resolves these sites through the file's imports and drops a name match it disagrees
        # with (pipeline/languages/ts_calls.py).
        edge.metadata = {**(edge.metadata or {}), "placeholder_name": symbol_name}
        if resolved_id:
            edge.target_id = resolved_id
            resolved += 1
        else:
            logger.debug("Unresolved target stays dangling: __unresolved__:%s", symbol_name)

    return resolved, total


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
