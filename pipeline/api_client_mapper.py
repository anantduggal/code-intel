"""Detect FE API calls (request.get/post/put/delete/patch, fetchEventSource).

Creates APICall nodes with method, normalized URL path, target classification
(internal/s3/external), and source metadata. One node per call site.

Pipeline stage: takes a KnowledgeGraph + frontend_root, returns enriched graph
with APICall nodes and CALLS_ENDPOINT edges to matching BE Endpoint nodes.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from tree_sitter import Language, Parser
from tree_sitter_typescript import language_tsx, language_typescript

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.scan import held, read_file
from pipeline.ts_recover import parse_ts

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch"})

_TSX_LANGUAGE = Language(language_tsx())
_TS_LANGUAGE = Language(language_typescript())

# Regex for normalizing BE-style path parameters: {param_name} -> :param
_BE_PARAM_RE = re.compile(r"\{[^}]+\}")
# Regex for stripping query params
_QUERY_RE = re.compile(r"\?.*$")

# API module glob patterns relative to frontend_root
_API_MODULE_GLOBS = [
    "packages/app/src/api/modules/*.ts",
    "packages/app/src/api/*.ts",
]

# Pre-filter text markers -- only parse files containing these
_PREFILTER_MARKERS = (b"request.", b"fetchEventSource")


# ---------------------------------------------------------------------------
# URL normalization
# ---------------------------------------------------------------------------


def _normalize_path(path: str) -> str:
    """Normalize a URL path for matching.

    - Strip query params after ?
    - Replace {param_name} (BE style) with :param
    - Ensure leading /
    """
    path = _QUERY_RE.sub("", path)
    path = _BE_PARAM_RE.sub(":param", path)
    if path and not path.startswith("/"):
        path = "/" + path
    return path


def _normalize_fe_template(template_node: Any) -> str:
    """Extract path from template_string, replacing interpolations with :param.

    Handles: `/v1/project/${id}` -> /v1/project/:param
    Handles: `/v1/sessions/${sid}/messages/${mid}` -> /v1/sessions/:param/messages/:param
    Handles: `/v1/widget_style.${action}` -> /v1/widget_style.:param
    Skips ` delimiters (type == "`").
    """
    parts: list[str] = []
    skip_first_sub = False

    # Check if first substitution is GlobalConfig.API_PREFIX
    for child in template_node.children:
        if child.type == "template_substitution":
            inner_text = child.text.decode("utf-8")
            if "GlobalConfig.API_PREFIX" in inner_text:
                skip_first_sub = True
            break

    first_sub_skipped = False
    for child in template_node.children:
        if child.type == "string_fragment":
            parts.append(child.text.decode("utf-8"))
        elif child.type == "template_substitution":
            if skip_first_sub and not first_sub_skipped:
                first_sub_skipped = True
                continue
            parts.append(":param")
        # Skip ` delimiters and other punctuation

    return "".join(parts)


# ---------------------------------------------------------------------------
# Target classification
# ---------------------------------------------------------------------------


def _classify_target(url_path: str) -> str:
    """Classify URL target: internal, s3, or external.

    - /v1/ or /v2/ prefix -> internal
    - amazonaws or s3. substring -> s3
    - Everything else -> external
    """
    if url_path.startswith(("/v1/", "/v2/")):
        return "internal"
    if "amazonaws" in url_path or "s3." in url_path:
        return "s3"
    return "external"


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------


def _is_request_call(call_node: Any) -> tuple[str, Any] | None:
    """Check if call_expression is request.{method}(...).

    Returns (http_method, arguments_node) or None.
    """
    func = call_node.child_by_field_name("function")
    if func is None or func.type != "member_expression":
        return None

    obj = func.child_by_field_name("object")
    prop = func.child_by_field_name("property")
    if obj is None or prop is None:
        return None

    if obj.text != b"request":
        return None

    method = prop.text.decode("utf-8")
    if method not in _HTTP_METHODS:
        return None

    args = call_node.child_by_field_name("arguments")
    if args is None:
        return None

    return (method.upper(), args)


def _is_fetch_event_source_call(call_node: Any) -> Any | None:
    """Check if call_expression is fetchEventSource(...).

    Returns arguments_node or None.
    """
    func = call_node.child_by_field_name("function")
    if func is None:
        return None

    if func.type == "identifier" and func.text == b"fetchEventSource":
        return call_node.child_by_field_name("arguments")

    return None


def _extract_url_from_args(args_node: Any) -> tuple[str, str]:
    """Extract URL path from the first argument of a request/fetchEventSource call.

    Returns (normalized_path, url_type) where url_type is 'static', 'template', or 'unresolvable'.
    """
    first_arg = None
    for child in args_node.children:
        if child.type in ("string", "template_string"):
            first_arg = child
            break

    if first_arg is None:
        return ("", "unresolvable")

    if first_arg.type == "string":
        raw = first_arg.text.decode("utf-8")
        # Strip quotes (single or double)
        path = raw.strip("'\"")
        return (_normalize_path(path), "static")

    if first_arg.type == "template_string":
        path = _normalize_fe_template(first_arg)
        return (_normalize_path(path), "template")

    return ("", "unresolvable")


def _resolve_fetch_event_source_url(call_node: Any, source_bytes: bytes) -> tuple[str, str] | None:
    """Resolve fetchEventSource URL when first arg is an identifier (variable reference).

    Handles two patterns:
    1. Variable assigned a template_string: const url = `${GlobalConfig.API_PREFIX}/v1/...`
    2. Concatenation passed directly: GlobalConfig.API_PREFIX + '/v1/...'

    Returns (normalized_path, url_type) or None if unresolvable.
    """
    args = call_node.child_by_field_name("arguments")
    if args is None:
        return None

    # Find the first argument
    first_arg = None
    for child in args.children:
        if child.type not in ("(", ")", ","):
            first_arg = child
            break

    if first_arg is None:
        return None

    # Case 1: Direct template_string or string as first arg
    if first_arg.type in ("string", "template_string"):
        return _extract_url_from_args(args)

    # Case 2: Binary expression (GlobalConfig.API_PREFIX + '/v1/...')
    if first_arg.type == "binary_expression":
        return _resolve_binary_expression(first_arg)

    # Case 3: Identifier -- search backward for variable assignment
    if first_arg.type == "identifier":
        var_name = first_arg.text.decode("utf-8")
        return _find_variable_url(call_node, var_name)

    return None


def _resolve_binary_expression(node: Any) -> tuple[str, str] | None:
    """Resolve GlobalConfig.API_PREFIX + '/v1/...' -> /v1/...

    The left side is GlobalConfig.API_PREFIX (stripped), right is the string path.
    """
    right = node.child_by_field_name("right")
    if right is None:
        return None

    if right.type == "string":
        raw = right.text.decode("utf-8")
        path = raw.strip("'\"")
        return (_normalize_path(path), "static")

    return None


def _find_variable_url(call_node: Any, var_name: str) -> tuple[str, str] | None:
    """Search backward from call_node in the same function scope for variable assignment.

    Looks for: const {var_name} = `${GlobalConfig.API_PREFIX}/v1/...`
    """
    # Walk up to find the enclosing function body / statement_block
    parent = call_node.parent
    while parent is not None:
        if parent.type in ("statement_block", "program"):
            break
        parent = parent.parent

    if parent is None:
        return None

    # Search all descendants for variable declarator with matching name
    stack = list(parent.children)
    while stack:
        node = stack.pop()
        if node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            if name_node is not None and name_node.text.decode("utf-8") == var_name:
                value_node = node.child_by_field_name("value")
                if value_node is not None:
                    if value_node.type == "template_string":
                        path = _normalize_fe_template(value_node)
                        return (_normalize_path(path), "template")
                    if value_node.type == "binary_expression":
                        return _resolve_binary_expression(value_node)
        # Don't recurse into nested functions
        if node.type not in (
            "function_declaration",
            "arrow_function",
            "method_definition",
        ):
            stack.extend(node.children)

    return None


def _find_enclosing_function(node: Any) -> str:
    """Find the name of the enclosing function for a node.

    Returns the function name or '<module>' if at top level.
    """
    parent = node.parent
    while parent is not None:
        if parent.type in ("function_declaration", "method_definition"):
            name_node = parent.child_by_field_name("name")
            if name_node is not None:
                return name_node.text.decode("utf-8")
        elif parent.type == "variable_declarator":
            # Arrow function assigned to variable: const foo = () => { ... }
            name_node = parent.child_by_field_name("name")
            if name_node is not None:
                return name_node.text.decode("utf-8")
        parent = parent.parent
    return "<module>"


# ---------------------------------------------------------------------------
# Core extraction
# ---------------------------------------------------------------------------


def _extract_api_calls(frontend_root: Path) -> list[dict[str, Any]]:
    """Walk FE API files, extract all request.* and fetchEventSource calls.

    Returns list of dicts with keys: method, url_path, url_type, target,
    file_path, source_line, func_name.
    """
    results: list[dict[str, Any]] = []

    # Collect target files
    found = (str(f.relative_to(frontend_root)) for pattern in _API_MODULE_GLOBS for f in frontend_root.glob(pattern))

    for filepath in sorted(frontend_root / name for name in held(frontend_root, found)):
        source_bytes = read_file(frontend_root, str(filepath.relative_to(frontend_root))) or b""

        # Pre-filter: skip files without request. or fetchEventSource
        if not any(marker in source_bytes for marker in _PREFILTER_MARKERS):
            continue

        # Select grammar
        if filepath.suffix == ".tsx":
            lang = _TSX_LANGUAGE
        else:
            lang = _TS_LANGUAGE

        parser = Parser(lang)
        tree = parse_ts(parser, source_bytes)

        rel_path = str(filepath.relative_to(frontend_root))

        # Stack-based AST traversal
        stack = [tree.root_node]
        while stack:
            node = stack.pop()

            if node.type == "call_expression":
                call_data = _process_call_expression(node, rel_path, source_bytes)
                if call_data is not None:
                    results.append(call_data)

            # Recurse into children
            stack.extend(reversed(node.children))

    return results


def _process_call_expression(
    call_node: Any,
    rel_path: str,
    source_bytes: bytes,
) -> dict[str, Any] | None:
    """Process a single call_expression node.

    Returns a dict with call metadata or None if not a recognized API call.
    """
    # Check request.{method}(...)
    request_result = _is_request_call(call_node)
    if request_result is not None:
        method, args = request_result
        url_path, url_type = _extract_url_from_args(args)
        if not url_path:
            return None
        target = _classify_target(url_path)
        func_name = _find_enclosing_function(call_node)
        return {
            "method": method,
            "url_path": url_path,
            "url_type": url_type,
            "target": target,
            "file_path": rel_path,
            "source_line": call_node.start_point[0] + 1,
            "func_name": func_name,
        }

    # Check fetchEventSource(...)
    fes_args = _is_fetch_event_source_call(call_node)
    if fes_args is not None:
        result = _resolve_fetch_event_source_url(call_node, source_bytes)
        if result is not None:
            url_path, url_type = result
            if url_path:
                target = _classify_target(url_path)
                func_name = _find_enclosing_function(call_node)
                return {
                    "method": "POST",  # fetchEventSource is always POST-like
                    "url_path": url_path,
                    "url_type": url_type,
                    "target": target,
                    "file_path": rel_path,
                    "source_line": call_node.start_point[0] + 1,
                    "func_name": func_name,
                }

    return None


# ---------------------------------------------------------------------------
# Public API -- map_api_clients (graph enrichment entry point)
# ---------------------------------------------------------------------------


def map_api_clients(
    graph: KnowledgeGraph,
    frontend_root: Path,
) -> KnowledgeGraph:
    """Main entry point. Called from cli.py after TS parsing + import resolution.

    Extracts FE API calls, creates APICall nodes, and builds CALLS_ENDPOINT
    edges to matching BE Endpoint nodes.
    """
    # Step 1: Build normalized endpoint index from existing BE Endpoint nodes
    endpoint_index = _build_endpoint_index(graph)

    # Step 2: Scan FE files for request.* and fetchEventSource calls
    api_calls = _extract_api_calls(frontend_root)

    # Step 3: Create APICall nodes and CALLS_ENDPOINT edges
    node_count, edge_count = _create_nodes_and_edges(graph, api_calls, endpoint_index)

    logger.info("Created %d APICall nodes, %d CALLS_ENDPOINT edges", node_count, edge_count)
    return graph


def _build_endpoint_index(graph: KnowledgeGraph) -> dict[str, list[str]]:
    """Build {METHOD:normalized_path} -> [endpoint_node_ids] for O(1) lookup."""
    index: dict[str, list[str]] = {}
    for node in graph.iter_nodes():
        if node.kind != NodeKind.ENDPOINT:
            continue
        meta = node.metadata or {}
        route_path = meta.get("route_path", "")
        http_method = meta.get("http_method", "")
        if not route_path or not http_method:
            continue
        normalized = _normalize_path(route_path)
        key = f"{http_method.upper()}:{normalized}"
        index.setdefault(key, []).append(node.id)
    return index


def _create_nodes_and_edges(
    graph: KnowledgeGraph,
    api_calls: list[dict[str, Any]],
    endpoint_index: dict[str, list[str]],
) -> tuple[int, int]:
    """Create APICall nodes and CALLS_ENDPOINT edges for each extracted call."""
    node_count = 0
    edge_count = 0

    for call in api_calls:
        method = call["method"]
        url_path = call["url_path"]
        rel_path = call["file_path"]
        source_line = call["source_line"]

        node_id = f"apicall:{method}:{url_path}:{rel_path}:{source_line}"
        node = Node(
            id=node_id,
            name=f"{method} {url_path}",
            kind=NodeKind.API_CALL,
            file_path=f"frontend/{rel_path}",
            start_line=source_line,
            metadata={
                "http_method": method,
                "url_path": url_path,
                "url_type": call["url_type"],
                "target": call["target"],
                "func_name": call["func_name"],
            },
        )
        graph.add_node(node)
        node_count += 1

        # Only create CALLS_ENDPOINT edges for internal calls
        if call["target"] == "internal":
            key = f"{method}:{url_path}"
            matched_ids = endpoint_index.get(key, [])
            if matched_ids:
                node.metadata["matched"] = True  # type: ignore[index]
                # Confidence: 0.95 for static URLs, 0.85 for template URLs
                confidence = 0.85 if call.get("url_type") == "template" else 0.95
                for ep_id in matched_ids:
                    edge = Edge(
                        source_id=node_id,
                        target_id=ep_id,
                        type=EdgeType.CALLS_ENDPOINT,
                        confidence=confidence,
                    )
                    graph.add_edge(edge)
                    edge_count += 1
            else:
                node.metadata["matched"] = False  # type: ignore[index]

    return node_count, edge_count
