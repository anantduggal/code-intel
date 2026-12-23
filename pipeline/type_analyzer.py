"""Create USES_TYPE edges from function/method type annotations.

Pipeline stage: takes a KnowledgeGraph enriched with IMPORTS edges (Phase 4)
and function/method nodes (Phase 3), re-parses source files with tree-sitter
to extract parameter and return type annotations, resolves type names to
target nodes through pipeline.type_names (as heritage resolves base classes), and
creates USES_TYPE edges.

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
from code_intel.models import Edge
from pipeline.parse_cache import cached_parse
from pipeline.source import read_source
from pipeline.symbol_table import SymbolTable
from pipeline.type_names import TypeNames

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
    # Resolution reads the whole graph: a type can be defined anywhere
    names = TypeNames(graph, repo_path)

    # Cache parsed files to avoid re-parsing the same file for multiple functions
    parsed_cache: dict[str, Any] = {}
    definitions: dict[str, dict[tuple[str, int, int], Any]] = {}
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

        if node.file_path not in definitions:
            definitions[node.file_path] = _index_functions(tree.root_node)
        func_ast = definitions[node.file_path].get((node.name, node.start_line, node.end_line))
        if func_ast is None:
            continue

        # Extract type names from parameters and return type
        seen_edges: set[tuple[str, str]] = set()  # (target_id, context) dedup

        # Parameter types
        param_types = _extract_param_types(func_ast)
        for type_name in param_types:
            for target_id, confidence in names.resolve(type_name, node).items():
                if target_id == node.id:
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
                        confidence=confidence,
                        metadata={"context": "param"},
                    )
                )
                uses_type_count += 1

        # Return type
        return_types = _extract_return_types(func_ast)
        for type_name in return_types:
            for target_id, confidence in names.resolve(type_name, node).items():
                if target_id == node.id:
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
                        confidence=confidence,
                        metadata={"context": "return"},
                    )
                )
                uses_type_count += 1

    names.record_sources()
    logger.info("Type analysis complete: %d USES_TYPE edges created", uses_type_count)

    return graph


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
        source = read_source(repo_path / file_path)
    except OSError:
        cache[file_path] = None
        return None

    tree = cached_parse(parser, source)
    if tree.root_node.has_error:
        cache[file_path] = None
        return None

    cache[file_path] = tree
    return tree


def _index_functions(root: Any) -> dict[tuple[str, int, int], Any]:
    """Index the same top-level and class definitions in source order, once per file."""
    result = {}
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
            result.setdefault((name, node_start, node_end), actual)

        elif actual.type == "class_definition":
            # Recurse into class body for methods
            body = actual.child_by_field_name("body")
            if body:
                for key, function in _index_functions(body).items():
                    result.setdefault(key, function)
    return result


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
