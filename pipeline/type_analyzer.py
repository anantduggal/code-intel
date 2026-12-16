"""Create USES_TYPE edges from function/method type annotations.

Pipeline stage: takes a KnowledgeGraph enriched with IMPORTS edges (Phase 4)
and function/method nodes (Phase 3), re-parses source files with tree-sitter
to extract parameter and return type annotations, resolves type names to
target nodes, and creates USES_TYPE edges.

Edge semantics:
  - USES_TYPE with metadata {"context": "param"} for parameter annotations
  - USES_TYPE with metadata {"context": "return"} for return type annotations
  - Confidence always 1.0 (structural facts)
  - Generic types unwrapped: Optional[X] -> X, Union[X, Y] -> X, Y
  - Primitive types skipped (str, int, float, bool, bytes, None, Any, type)
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.constants import BUILTIN_TYPE_SKIP, TYPE_WRAPPERS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable

logger = logging.getLogger(__name__)

PY_LANGUAGE = Language(tree_sitter_python.language())


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def analyze_types(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    repo_path: Path,
    changed_files: set[str] | None = None,
) -> KnowledgeGraph:
    """Create USES_TYPE edges from function/method type annotations.

    Args:
        graph: KnowledgeGraph with nodes + IMPORTS edges from Phases 2-4.
        symbol_table: SymbolTable mapping qualified_name -> Node.
        repo_path: Absolute path to the repository root.
        changed_files: If provided, only create edges for functions in these files.
            Unchanged files' type edges are preserved from the previous build.

    Returns:
        The same KnowledgeGraph enriched with USES_TYPE edges.
    """
    # Build resolution indexes (always full — resolution targets can be anywhere)
    import_name_index = _build_import_name_index(graph)
    same_file_class_index = _build_same_file_class_index(graph)
    external_modules = _collect_existing_externals(graph)

    # Cache parsed files to avoid re-parsing the same file for multiple functions
    parsed_cache: dict[str, Any] = {}
    parser = Parser(PY_LANGUAGE)

    uses_type_count = 0

    for node in list(graph.iter_nodes()):  # snapshot: loop creates ExternalModule nodes
        if node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
            continue
        if not node.file_path.endswith(".py"):  # annotations are read with the Python grammar only
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        if node.start_line is None or node.end_line is None:
            continue

        tree = _get_parsed_tree(node.file_path, repo_path, parser, parsed_cache)
        if tree is None:
            continue

        func_ast = _find_function_node(tree.root_node, node.name, node.start_line, node.end_line)
        if func_ast is None:
            continue

        # Extract type names from parameters and return type
        seen_edges: set[tuple[str, str]] = set()  # (target_id, context) dedup

        # Parameter types
        param_types = _extract_param_types(func_ast)
        for type_name in param_types:
            target_id = _resolve_type_name(type_name, node.file_path, import_name_index, same_file_class_index, external_modules, graph)
            if target_id is None or target_id == node.id:
                continue
            edge_key = (target_id, "param")
            if edge_key in seen_edges:
                continue
            seen_edges.add(edge_key)
            graph.add_edge(
                Edge(
                    source_id=node.id,
                    target_id=target_id,
                    type=EdgeType.USES_TYPE,
                    confidence=1.0,
                    metadata={"context": "param"},
                )
            )
            uses_type_count += 1

        # Return type
        return_types = _extract_return_types(func_ast)
        for type_name in return_types:
            target_id = _resolve_type_name(type_name, node.file_path, import_name_index, same_file_class_index, external_modules, graph)
            if target_id is None or target_id == node.id:
                continue
            edge_key = (target_id, "return")
            if edge_key in seen_edges:
                continue
            seen_edges.add(edge_key)
            graph.add_edge(
                Edge(
                    source_id=node.id,
                    target_id=target_id,
                    type=EdgeType.USES_TYPE,
                    confidence=1.0,
                    metadata={"context": "return"},
                )
            )
            uses_type_count += 1

    logger.info("Type analysis complete: %d USES_TYPE edges created", uses_type_count)

    return graph


# ---------------------------------------------------------------------------
# Index builders (duplicated from heritage.py to keep modules independent)
# ---------------------------------------------------------------------------


def _build_import_name_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, local_name) -> target_node_id from IMPORTS edges."""
    index: dict[tuple[str, str], str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.IMPORTS):
        source_parts = edge.source_id.rsplit(":", 2)
        if len(source_parts) < 3:
            continue
        file_path = source_parts[0]

        alias = edge.metadata.get("alias")
        if alias:
            local_name = alias
        else:
            target_parts = edge.target_id.rsplit(":", 2)
            if len(target_parts) < 3:
                continue
            local_name = target_parts[1]

        index[(file_path, local_name)] = edge.target_id
    return index


def _build_same_file_class_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, class_name) -> class_node_id for same-file resolution."""
    index: dict[tuple[str, str], str] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.CLASS:
            index[(node.file_path, node.name)] = node.id
    return index


def _collect_existing_externals(
    graph: KnowledgeGraph,
) -> dict[str, Node]:
    """Collect existing ExternalModule nodes keyed by root package name."""
    externals: dict[str, Node] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.EXTERNAL_MODULE:
            parts = node.id.split(":", 2)
            if len(parts) >= 2:
                pkg = parts[1]
                externals[pkg] = node
    return externals


# ---------------------------------------------------------------------------
# File parsing and function node lookup
# ---------------------------------------------------------------------------


def _get_parsed_tree(
    file_path: str,
    repo_path: Path,
    parser: Parser,
    cache: dict[str, Any],
) -> Any | None:
    """Parse a file and cache the result. Returns None on error."""
    if file_path in cache:
        return cache[file_path]

    try:
        source = (repo_path / file_path).read_bytes()
    except OSError:
        cache[file_path] = None
        return None

    tree = parser.parse(source)
    if tree.root_node.has_error:
        cache[file_path] = None
        return None

    cache[file_path] = tree
    return tree


def _find_function_node(
    root: Any,
    func_name: str,
    start_line: int,
    end_line: int,
) -> Any | None:
    """Find a function/method definition in the AST by name and line range.

    Walks the AST recursively, handles decorated definitions, and matches
    by both name and line range for disambiguation.
    """
    for child in root.children:
        actual = child
        if child.type == "decorated_definition":
            definition = child.child_by_field_name("definition")
            if definition is None:
                continue
            actual = definition

        if actual.type == "function_definition":
            name_node = actual.child_by_field_name("name")
            if name_node is None:
                continue
            name = name_node.text.decode("utf-8", errors="replace")
            node_start = actual.start_point[0] + 1
            node_end = actual.end_point[0] + 1
            if name == func_name and node_start == start_line and node_end == end_line:
                return actual

        elif actual.type == "class_definition":
            # Recurse into class body for methods
            body = actual.child_by_field_name("body")
            if body:
                result = _find_function_node(body, func_name, start_line, end_line)
                if result is not None:
                    return result

    return None


# ---------------------------------------------------------------------------
# Type annotation extraction
# ---------------------------------------------------------------------------


def _extract_param_types(func_node: Any) -> list[str]:
    """Extract type names from function parameter annotations.

    Handles both typed_parameter (x: Type) and typed_default_parameter
    (x: Type = default). Skips 'self' and 'cls' parameters.
    """
    params_node = func_node.child_by_field_name("parameters")
    if params_node is None:
        return []

    type_names: list[str] = []
    for child in params_node.children:
        if child.type not in ("typed_parameter", "typed_default_parameter"):
            continue

        # Get parameter name — skip self and cls
        name_node = child.child_by_field_name("name")
        if name_node is not None:
            param_name = name_node.text.decode("utf-8", errors="replace")
            if param_name in ("self", "cls"):
                continue

        # Get the type annotation
        type_node = child.child_by_field_name("type")
        if type_node is not None:
            type_names.extend(_extract_type_names(type_node))

    return type_names


def _extract_return_types(func_node: Any) -> list[str]:
    """Extract type names from function return type annotation."""
    return_type = func_node.child_by_field_name("return_type")
    if return_type is None:
        return []
    return _extract_type_names(return_type)


def _extract_type_names(type_node: Any) -> list[str]:
    """Recursively extract concrete type names from a tree-sitter type node.

    Unwraps generics: Optional[X] -> ["X"], Union[X, Y] -> ["X", "Y"]
    Skips builtins: str, int, float, bool, etc.
    Returns the inner type names that represent actual class dependencies.
    """
    if type_node is None:
        return []

    result: list[str] = []

    # Walk actual content children
    for child in type_node.children:
        result.extend(_extract_from_type_child(child))

    # If no children matched, the type node itself may be the content
    if not result and type_node.type == "identifier":
        name = type_node.text.decode("utf-8", errors="replace")
        if name not in BUILTIN_TYPE_SKIP and name not in TYPE_WRAPPERS:
            result.append(name)

    if not result and type_node.type == "attribute":
        result.append(type_node.text.decode("utf-8", errors="replace"))

    if not result and type_node.type == "generic_type":
        result.extend(_extract_from_type_child(type_node))

    if not result and type_node.type in ("union_type", "binary_operator"):
        result.extend(_extract_from_type_child(type_node))

    if not result and type_node.type == "none":
        return []

    return result


def _extract_from_type_child(node: Any) -> list[str]:
    """Extract type names from a child of a type node."""
    if node.type == "identifier":
        name = node.text.decode("utf-8", errors="replace")
        if name in BUILTIN_TYPE_SKIP or name in TYPE_WRAPPERS:
            return []
        return [name]

    if node.type == "generic_type":
        outer_name = ""
        for c in node.children:
            if c.type == "identifier":
                outer_name = c.text.decode("utf-8", errors="replace")
            elif c.type == "type_parameter":
                if outer_name in TYPE_WRAPPERS or outer_name in BUILTIN_TYPE_SKIP:
                    # Unwrap: extract inner types
                    inner: list[str] = []
                    for tc in c.named_children:
                        inner.extend(_extract_type_names(tc))
                    return inner
                else:
                    # Non-wrapper generic: the outer IS the type (e.g., MyGeneric[T])
                    result: list[str] = [outer_name] if outer_name not in BUILTIN_TYPE_SKIP else []
                    for tc in c.named_children:
                        result.extend(_extract_type_names(tc))
                    return result
        if outer_name and outer_name not in BUILTIN_TYPE_SKIP and outer_name not in TYPE_WRAPPERS:
            return [outer_name]
        return []

    if node.type in ("union_type", "binary_operator"):
        # X | Y syntax (PEP 604): extract both sides
        result = []
        for c in node.children:
            if c.type == "type":
                result.extend(_extract_type_names(c))
            elif c.type == "identifier":
                name = c.text.decode("utf-8", errors="replace")
                if name not in BUILTIN_TYPE_SKIP:
                    result.append(name)
            elif c.type in ("generic_type", "attribute", "none", "union_type", "binary_operator"):
                result.extend(_extract_type_names(c))
        return result

    if node.type == "attribute":
        # module.Type -> use the full dotted name
        return [node.text.decode("utf-8", errors="replace")]

    if node.type == "none":
        return []  # None is in skip list

    return []


# ---------------------------------------------------------------------------
# Type name resolution
# ---------------------------------------------------------------------------


def _resolve_type_name(
    type_name: str,
    file_path: str,
    import_name_index: dict[tuple[str, str], str],
    same_file_class_index: dict[tuple[str, str], str],
    external_modules: dict[str, Node],
    graph: KnowledgeGraph,
) -> str | None:
    """Resolve a type name to a node ID.

    Resolution cascade:
    1. Same-file class index
    2. Import name index
    3. Dotted name resolution
    4. Fallback: ExternalModule
    """
    # Handle dotted names
    if "." in type_name:
        return _resolve_dotted_type(type_name, file_path, import_name_index, external_modules, graph)

    # 1. Same-file class
    target_id = same_file_class_index.get((file_path, type_name))
    if target_id is not None:
        return target_id

    # 2. Import-resolved
    target_id = import_name_index.get((file_path, type_name))
    if target_id is not None:
        return target_id

    # 3. Fallback: ExternalModule
    return _get_or_create_external(type_name, external_modules, graph).id


def _resolve_dotted_type(
    type_name: str,
    file_path: str,
    import_name_index: dict[tuple[str, str], str],
    external_modules: dict[str, Node],
    graph: KnowledgeGraph,
) -> str:
    """Resolve a dotted type name (e.g., 'models.User')."""
    root = type_name.split(".")[0]

    target_id = import_name_index.get((file_path, root))
    if target_id is not None:
        if ":ExternalModule" in target_id:
            return target_id
        return target_id

    return _get_or_create_external(root, external_modules, graph).id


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
