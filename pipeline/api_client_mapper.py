"""Detect FE API calls (request.get/post/put/delete/patch, fetchEventSource).

Creates APICall nodes with method, normalized URL path, the host where the address
names one, and source metadata. One node per call site.

Pipeline stage: takes a KnowledgeGraph + frontend_root, returns enriched graph
with APICall nodes and CALLS_ENDPOINT edges to matching BE Endpoint nodes.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tree_sitter import Language, Parser
from tree_sitter import Node as SyntaxNode
from tree_sitter_typescript import language_tsx, language_typescript

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.frameworks.route_match import ANY, OWN_TEXT, Route, RouteTable, path_parts, segment_score
from pipeline.scan import held, read_file
from pipeline.ts_recover import parse_ts

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch"})

_TSX_LANGUAGE = Language(language_tsx())
_TS_LANGUAGE = Language(language_typescript())

_COMPUTED = ":param"  # a computed part of an address, as url_path shows it
_HOST_RE = re.compile(r"(?:https?:)?//([^/?#]*)")
_MAX_POSSIBLE = 3  # routes that a call may reach; more say nothing

# API module glob patterns relative to frontend_root
_API_MODULE_GLOBS = [
    "packages/app/src/api/modules/*.ts",
    "packages/app/src/api/*.ts",
]

# Pre-filter text markers -- only parse files containing these
_PREFILTER_MARKERS = (b"request.", b"fetchEventSource")


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Address:
    """What the source says of a request's address."""

    path: str  # leading "/", no query string, _COMPUTED for each computed part
    host: str | None = None  # the host it names: another server, unless a setting says otherwise
    open_start: bool = False  # something computed stands before the path: a base address, a prefix

    @classmethod
    def read(cls, text: str) -> _Address:
        """The address in *text*, where ANY stands for each computed part."""
        named = _HOST_RE.match(text)
        host = named.group(1) if named else None
        rest = text[named.end() :] if named else text
        path = re.split(r"[?#]", rest, maxsplit=1)[0]
        unread_host = host is not None and set(host.split(":")[0]) == {ANY}  # `${host}:8080`; `${shop}.example` names one
        open_start = unread_host or (host is None and path.startswith(ANY))
        path = path.lstrip(ANY) or (ANY if open_start and not named else "")
        path = path if path.startswith("/") else "/" + path
        return cls(path.replace(ANY, _COMPUTED), None if open_start or host is None else host.replace(ANY, _COMPUTED), open_start)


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


def _text(node: SyntaxNode | None) -> str:
    """The text an expression gives, with ANY for each part that is computed."""
    if node is None:
        return ANY
    if node.type in ("string", "template_string"):
        return "".join(c.text.decode("utf-8") if c.type == "string_fragment" and c.text else ANY for c in node.named_children)
    if node.type == "binary_expression" and any(c.type == "+" for c in node.children):
        return _text(node.child_by_field_name("left")) + _text(node.child_by_field_name("right"))
    return ANY


def _variable(at: SyntaxNode, name: bytes | None) -> SyntaxNode | None:
    """The value of the variable *name* declared in the block around *at*, not in a function inside it."""
    block = at.parent
    while block is not None and block.type not in ("statement_block", "program"):
        block = block.parent
    stack = list(block.children) if block is not None else []
    while stack:
        node = stack.pop()
        if node.type == "variable_declarator" and (declared := node.child_by_field_name("name")) is not None and declared.text == name:
            return node.child_by_field_name("value")
        if node.type not in ("function_declaration", "arrow_function", "method_definition"):
            stack.extend(node.children)
    return None


def _address_in(args: SyntaxNode, variables: bool) -> tuple[_Address, str] | None:
    """The address a call is given first, and "static", "template" or "variable"; None when nothing of it can be read."""
    first = next((c for c in args.named_children if c.type != "comment"), None)
    named = False
    if variables and first is not None and first.type == "identifier":
        first, named = _variable(first, first.text), True
    text = _text(first) if first is not None else ""
    if first is None or not text or (text == ANY and first.type != "template_string"):
        return None
    return _Address.read(text), "variable" if named else "template" if ANY in text else "static"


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

    Returns list of dicts with keys: method, address, url_type, file_path,
    source_line, source_column, func_name.
    """
    results: list[dict[str, Any]] = []

    # Collect target files
    found = (str(f.relative_to(frontend_root)) for pattern in _API_MODULE_GLOBS for f in frontend_root.glob(pattern))

    for filepath in sorted(frontend_root / name for name in held(frontend_root, found)):
        source_bytes = read_file(frontend_root, str(filepath.relative_to(frontend_root)), source=True) or b""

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
                call_data = _process_call_expression(node, rel_path)
                if call_data is not None:
                    results.append(call_data)

            # Recurse into children
            stack.extend(reversed(node.children))

    return results


def _process_call_expression(call_node: Any, rel_path: str) -> dict[str, Any] | None:
    """A request call's facts; None if it is not one, or if nothing of its address can be read."""
    request = _is_request_call(call_node)
    method, args = request or ("POST", _is_fetch_event_source_call(call_node))  # an event source posts
    found = _address_in(args, variables=request is None) if args is not None else None
    if found is None:
        return None
    address, url_type = found
    return {
        "method": method,
        "address": address,
        "url_type": url_type,
        "file_path": rel_path,
        "source_line": call_node.start_point[0] + 1,
        "source_column": call_node.start_point[1] + 1,
        "func_name": _find_enclosing_function(call_node),
    }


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
    api_calls = _extract_api_calls(frontend_root)  # request.* and fetchEventSource calls
    _add_api_calls(graph, api_calls)
    links = match_api_calls(graph)
    logger.info("Created %d APICall nodes, %d CALLS_ENDPOINT edges", len(api_calls), links)
    return graph


def _add_api_calls(graph: KnowledgeGraph, api_calls: list[dict[str, Any]]) -> None:
    """Create an APICall node for each extracted call."""
    for call in api_calls:
        method, address, rel_path, line = call["method"], call["address"], call["file_path"], call["source_line"]
        metadata = {
            "http_method": method,
            "url_path": address.path,
            "url_type": call["url_type"],
            "func_name": call["func_name"],
        }
        if address.host is not None:
            metadata["host"] = address.host
        if address.open_start:
            metadata["open_start"] = True
        graph.add_node(
            Node(
                # the column too: calls on one line may differ in their host only
                id=f"apicall:{method}:{address.path}:{rel_path}:{line}:{call['source_column']}",
                name=f"{method} {address.host or ''}{address.path}",
                kind=NodeKind.API_CALL,
                file_path=f"frontend/{rel_path}",
                start_line=line,
                metadata=metadata,
            )
        )


@dataclass(frozen=True)
class _Endpoint(Route):
    id: str


def match_api_calls(graph: KnowledgeGraph) -> int:
    """Link every API call of *graph* to the routes it reaches, and mark it ``matched`` or not; returns the number of links.
    A call that names another host has neither. No file is read, so an update does this for all calls: a route can come,
    move or go while its callers stay."""
    graph.remove_edges(graph.get_edges(EdgeType.CALLS_ENDPOINT))
    routes = RouteTable(_endpoints(graph))
    links: list[Edge] = []
    for node in graph.iter_nodes():
        call = node.metadata or {}
        if node.kind != NodeKind.API_CALL or "host" in call:
            continue
        found = _reached(routes, call["http_method"], call["url_path"], call["url_type"], bool(call.get("open_start")))
        node.metadata = {**call, "matched": bool(found)}
        links += [Edge(source_id=node.id, target_id=ep, type=EdgeType.CALLS_ENDPOINT, confidence=sure) for ep, sure in found]
    for link in links:
        graph.add_edge(link)
    return len(links)


def _endpoints(graph: KnowledgeGraph) -> Iterator[_Endpoint]:
    for node in graph.iter_nodes():
        meta = node.metadata or {}
        if node.kind == NodeKind.ENDPOINT and meta.get("route_path") and meta.get("http_method"):
            method, open_prefix = meta["http_method"].upper(), bool(meta.get("prefix_dynamic"))
            yield _Endpoint(method, path_parts(meta["route_path"]), node.id, open_prefix=open_prefix)


def _reached(routes: RouteTable[_Endpoint], method: str, path: str, url_type: str, open_start: bool) -> list[tuple[str, float]]:
    """The routes a call reaches, with how sure that is. One route is certain when all of the address is read and fits, each
    computed part in the place of a parameter. Else the call may reach the routes that fit best: then some of the route's
    own text has to be in the address, and too many such routes say nothing. An address that came through a variable is
    never certain: the variable is found by its name alone."""
    asked = path_parts(path.replace(_COMPUTED, ANY))
    best = routes.best_ends(method, asked) if open_start else routes.best(method, asked)
    read = not open_start and url_type != "variable"
    if len(best) == 1 and read and not best[0].open_prefix and all(map(_in_place, best[0].parts, asked)):
        return [(best[0].id, 0.85 if url_type == "template" else 0.95)]
    possible = [route for route in best if OWN_TEXT in _fits(route, asked)]
    return [(route.id, 0.6) for route in possible] if len(possible) <= _MAX_POSSIBLE else []


def _in_place(want: str, got: str) -> bool:
    """Whether what is computed in a segment stands exactly where the route has its parameters: ``${id}`` on ``{id}``, but
    not ``items${query}`` on ``{name}``."""
    return ANY not in got or re.sub(r"\{[^}]*\}", ANY, want) == got


def _fits(route: Route, asked: Sequence[str]) -> list[int | None]:
    return [segment_score(want, got) for want, got in zip(reversed(route.parts), reversed(asked), strict=False)]
