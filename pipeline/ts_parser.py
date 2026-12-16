"""Parse TypeScript/TSX files via tree-sitter, extract symbol nodes, build SymbolTable.

Pipeline stage: takes a KnowledgeGraph with frontend/-prefixed File nodes,
returns it enriched with Function/Class/Method/Interface/TypeAlias/Constant/Enum/
Component/Hook nodes and DEFINES/CALLS edges.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from tree_sitter import Language, Parser
from tree_sitter_typescript import language_tsx, language_typescript

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import _TS_EXTENSIONS

# The TypeScript grammar is used only for TS files without JSX; .tsx and every JavaScript file (which may hold
# JSX) use the TSX grammar, which parses plain JavaScript as well.
_TS_GRAMMAR_EXTENSIONS = frozenset({".ts", ".mts", ".cts"})

TSX_LANGUAGE = Language(language_tsx())
TS_LANGUAGE = Language(language_typescript())

# The last parse of each file in this process (graph path -> (source bytes, tree)): the call tracer reuses a tree
# whose source is unchanged instead of parsing the file again.
PARSED: dict[str, tuple[bytes, Any]] = {}

# ALL_CAPS constant name regex (same as Python parser)
_CONSTANT_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")

# Max lines for full body capture
_FULL_BODY_MAX_LINES = 10

# Declaration types that can appear inside export_statement
_DECLARATION_TYPES = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "class_declaration",
        "abstract_class_declaration",
        "interface_declaration",
        "type_alias_declaration",
        "enum_declaration",
        "lexical_declaration",
    }
)

# ---------------------------------------------------------------------------
# Phase 37: Component/Hook classification constants
# ---------------------------------------------------------------------------

# JSX AST node types that indicate JSX content
_JSX_TYPES = frozenset({"jsx_element", "jsx_self_closing_element"})

# Function boundary types -- do NOT recurse into these when scanning for JSX returns
_FUNC_BOUNDARY_TYPES = frozenset({"arrow_function", "function_declaration", "function_expression", "function"})

# Hook name regex: use followed by uppercase letter (e.g. useAuth, useState)
_HOOK_NAME_RE = re.compile(r"^use[A-Z]")

# Wrapper functions that wrap inner component functions
_WRAPPER_FUNCTIONS = frozenset({"memo", "forwardRef"})

# ---------------------------------------------------------------------------
# Phase 37: Layer derivation rules (ordered most specific first)
# ---------------------------------------------------------------------------

_LAYER_RULES: list[tuple[re.Pattern[str], str]] = [
    # Module subdirectory overrides (most specific first)
    (re.compile(r"packages/app/src/modules/[^/]+/hooks/"), "L5"),
    (re.compile(r"packages/app/src/modules/[^/]+/redux/"), "L4"),
    (re.compile(r"packages/app/src/modules/[^/]+/selector/"), "L4"),
    (re.compile(r"packages/app/src/modules/[^/]+/utils/"), "L1"),
    # Top-level directories
    (re.compile(r"packages/app/src/types/"), "L0"),
    (re.compile(r"packages/app/src/(utils|helpers|constants|featureflags|const)/"), "L1"),
    (re.compile(r"packages/app/src/(components|components-ui)/"), "L2"),
    (re.compile(r"packages/app/src/(api|services)/"), "L3"),
    (re.compile(r"packages/app/src/redux/"), "L4"),
    (re.compile(r"packages/app/src/(hooks|contexts)/"), "L5"),
    (re.compile(r"packages/app/src/(modules|business|layout|wrappers|voice|monetization|labs)/"), "L6"),
    (re.compile(r"packages/app/src/pages/"), "L7"),
    (re.compile(r"packages/app/src/routes/"), "L8"),
]


# ---------------------------------------------------------------------------
# Phase 37: Helper functions for Component/Hook classification
# ---------------------------------------------------------------------------


def _has_jsx_return(body_node: Any) -> bool:
    """Check if a function body returns JSX.

    Handles three patterns:
    - Arrow shorthand: body IS a jsx element (e.g. () => <div />)
    - Parenthesized expression: body is parenthesized_expression wrapping JSX
    - Block body: body is statement_block with return_statement containing JSX
    """
    if body_node is None:
        return False

    # Arrow shorthand: body is directly a JSX node
    if body_node.type in _JSX_TYPES:
        return True

    # Parenthesized expression wrapping JSX: () => (<div />)
    if body_node.type == "parenthesized_expression":
        for child in body_node.children:
            if child.type in _JSX_TYPES:
                return True

    # Block body: look for return statements with JSX
    if body_node.type == "statement_block":
        return _scan_for_jsx_return(body_node)

    return False


def _scan_for_jsx_return(node: Any) -> bool:
    """Walk a block body for return_statement containing JSX.

    Stops at function boundary types to avoid counting nested function JSX.
    """
    for child in node.children:
        # Do NOT recurse into nested function boundaries
        if child.type in _FUNC_BOUNDARY_TYPES:
            continue

        if child.type == "return_statement":
            # Check direct children for JSX
            for ret_child in child.children:
                if ret_child.type in _JSX_TYPES:
                    return True
                # Check inside parenthesized expression in return
                if ret_child.type == "parenthesized_expression":
                    for paren_child in ret_child.children:
                        if paren_child.type in _JSX_TYPES:
                            return True

        # Recurse into non-function blocks (if/else, try/catch, etc.)
        if _scan_for_jsx_return(child):
            return True

    return False


def _is_hook_name(name: str) -> bool:
    """Check if a name matches the React hook naming convention (use[A-Z]...)."""
    return bool(_HOOK_NAME_RE.match(name))


def _get_wrapper_name(callee_node: Any) -> str | None:
    """Check if callee is memo/forwardRef, handling both direct and member expression.

    Returns the wrapper name ("memo" or "forwardRef") or None.
    Handles: memo(...), React.memo(...), forwardRef(...), React.forwardRef(...)
    """
    if callee_node is None:
        return None

    if callee_node.type == "identifier":
        name = callee_node.text.decode("utf-8", errors="replace")
        if name in _WRAPPER_FUNCTIONS:
            return name

    elif callee_node.type == "member_expression":
        prop_node = callee_node.child_by_field_name("property")
        if prop_node:
            name = prop_node.text.decode("utf-8", errors="replace")
            if name in _WRAPPER_FUNCTIONS:
                return name

    return None


def _find_inner_function(args_node: Any) -> Any | None:
    """Extract arrow_function or function_expression from call arguments."""
    if args_node is None:
        return None

    for child in args_node.children:
        if child.type in ("arrow_function", "function_expression"):
            return child

    return None


def _derive_layer(file_path: str) -> str | None:
    """Derive architecture layer (L0-L8) from frontend/ file path."""
    rel = file_path.removeprefix("frontend/")
    for pattern, layer in _LAYER_RULES:
        if pattern.search(rel):
            return layer
    return None


def _add_layer_metadata(metadata: dict[str, Any], file_path: str) -> None:
    """Add layer metadata to a node's metadata dict if derivable."""
    layer = _derive_layer(file_path)
    if layer is not None:
        metadata["layer"] = layer


# ---------------------------------------------------------------------------
# Phase 37 Plan 02: RENDERS edge extraction from JSX tree walk
# ---------------------------------------------------------------------------


def _get_jsx_component_name(node: Any) -> str | None:
    """Extract component name from jsx_opening_element or jsx_self_closing_element.

    Returns PascalCase identifier, member expression (e.g. Motion.div), or None
    if the element is a lowercase HTML tag or a fragment (no identifier child).
    """
    for child in node.children:
        if child.type == "identifier":
            name = child.text.decode("utf-8", errors="replace")
            # Lowercase first char = HTML element, skip
            if name[0].islower():
                return None
            return name
        if child.type == "member_expression":
            return child.text.decode("utf-8", errors="replace")
    return None


def _walk_jsx(
    node: Any,
    edges: list[Edge],
    parent_id: str,
    file_path: str,
    in_conditional: bool = False,
    in_iterated: bool = False,
) -> None:
    """Recursively walk JSX tree and extract RENDERS edges for component references.

    Tracks conditional context (&&, ternary) and iterated context (.map()).
    """
    ntype = node.type

    # Self-closing component: <Header />
    if ntype == "jsx_self_closing_element":
        name = _get_jsx_component_name(node)
        if name is not None:
            meta: dict[str, Any] = {}
            if in_conditional:
                meta["conditional"] = True
            if in_iterated:
                meta["iterated"] = True
            edges.append(
                Edge(
                    source_id=parent_id,
                    target_id=f"__unresolved__:{name}",
                    type=EdgeType.RENDERS,
                    metadata=meta,
                )
            )
        return

    # Opening element of a jsx_element: <Wrapper>...</Wrapper>
    if ntype == "jsx_opening_element":
        name = _get_jsx_component_name(node)
        if name is not None:
            meta = {}
            if in_conditional:
                meta["conditional"] = True
            if in_iterated:
                meta["iterated"] = True
            edges.append(
                Edge(
                    source_id=parent_id,
                    target_id=f"__unresolved__:{name}",
                    type=EdgeType.RENDERS,
                    metadata=meta,
                )
            )
        return

    # Binary expression: flag && <Panel /> — left side is condition, right side is conditional
    if ntype == "binary_expression":
        # Check if operator is &&
        for child in node.children:
            if child.type == "&&":
                # Recurse all children with conditional=True
                for child2 in node.children:
                    _walk_jsx(child2, edges, parent_id, file_path, in_conditional=True, in_iterated=in_iterated)
                return

    # Ternary expression: flag ? <A /> : <B />
    if ntype == "ternary_expression":
        for child in node.children:
            _walk_jsx(child, edges, parent_id, file_path, in_conditional=True, in_iterated=in_iterated)
        return

    # Call expression: items.map(i => <Card />) — detect .map() calls
    if ntype == "call_expression":
        callee = node.child_by_field_name("function")
        if callee and callee.type == "member_expression":
            prop = callee.child_by_field_name("property")
            if prop and prop.text.decode("utf-8", errors="replace") == "map":
                # Recurse into arguments with iterated=True
                args = node.child_by_field_name("arguments")
                if args:
                    for child in args.children:
                        _walk_jsx(
                            child, edges, parent_id, file_path, in_conditional=in_conditional, in_iterated=True
                        )
                return

    # Default: recurse all children, propagating current context
    for child in node.children:
        _walk_jsx(child, edges, parent_id, file_path, in_conditional=in_conditional, in_iterated=in_iterated)


def _extract_renders_edges(body_node: Any, parent_id: str, file_path: str) -> list[Edge]:
    """Extract RENDERS edges from a Component's function body by walking its JSX tree."""
    edges: list[Edge] = []
    if body_node is None:
        return edges
    _walk_jsx(body_node, edges, parent_id, file_path)
    return edges


# ---------------------------------------------------------------------------
# Phase 37 Plan 02: USES_HOOK and data-fetch CALLS edge extraction
# ---------------------------------------------------------------------------

_DATA_FETCH_HOOKS = frozenset({"useSWR", "useQuery", "useMutation"})

_REACT_BUILTIN_HOOKS = frozenset({
    "useState",
    "useEffect",
    "useRef",
    "useMemo",
    "useCallback",
    "useContext",
    "useReducer",
    "useLayoutEffect",
    "useImperativeHandle",
    "useDebugValue",
    "useDeferredValue",
    "useTransition",
    "useId",
    "useSyncExternalStore",
    "useInsertionEffect",
})


def _extract_data_fetch_url(call_node: Any) -> str | None:
    """Extract URL from the first argument of a data-fetch hook call.

    Returns the URL string if the first arg is a string literal or template string,
    otherwise None.
    """
    args_node = call_node.child_by_field_name("arguments")
    if args_node is None:
        return None

    # Find first non-punctuation argument
    for child in args_node.children:
        if child.type in ("(", ")", ","):
            continue
        if child.type == "string":
            # Strip quotes
            return child.text.decode("utf-8", errors="replace").strip("'\"")
        if child.type == "template_string":
            # Extract string_fragment or template_content from template literal
            for tc in child.children:
                if tc.type in ("string_fragment", "template_content"):
                    return tc.text.decode("utf-8", errors="replace")
            return None
        # Non-string first argument (variable, array, etc.)
        return None

    return None


def _extract_hook_calls(body_node: Any, parent_id: str, file_path: str) -> list[Edge]:
    """Extract USES_HOOK and data-fetch CALLS edges from hook call expressions.

    Walks the function body for call_expression nodes where the callee matches
    the use[A-Z]* pattern. Classifies into:
    1. React builtins (useState, etc.) -> skipped
    2. Data-fetch hooks (useSWR, etc.) -> CALLS edge with hook_category metadata
    3. Local custom hooks -> USES_HOOK edge
    """
    edges: list[Edge] = []
    if body_node is None:
        return edges
    _walk_hook_calls(body_node, edges, parent_id, file_path)
    return edges


def _walk_hook_calls(
    node: Any,
    edges: list[Edge],
    parent_id: str,
    file_path: str,
) -> None:
    """Walk AST tree to find hook call expressions. Stops at function boundaries."""
    if node.type in _FUNC_BOUNDARY_TYPES:
        return

    if node.type == "call_expression":
        callee = node.child_by_field_name("function")
        if callee and callee.type == "identifier":
            name = callee.text.decode("utf-8", errors="replace")
            if _HOOK_NAME_RE.match(name):
                if name in _REACT_BUILTIN_HOOKS:
                    pass  # Skip builtins
                elif name in _DATA_FETCH_HOOKS:
                    url = _extract_data_fetch_url(node)
                    edges.append(
                        Edge(
                            source_id=parent_id,
                            target_id=f"__unresolved__:{name}",
                            type=EdgeType.CALLS,
                            # Resolved later by bare name across the repo: the global tier, as for Python.
                            confidence=0.5,
                            metadata={"hook_category": "data_fetch", "fetch_url": url, "resolution_tier": "global_fuzzy"},
                        )
                    )
                else:
                    # Local custom hook
                    edges.append(
                        Edge(
                            source_id=parent_id,
                            target_id=f"__unresolved__:{name}",
                            type=EdgeType.USES_HOOK,
                        )
                    )

    for child in node.children:
        _walk_hook_calls(child, edges, parent_id, file_path)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def parse_ts_repo(
    graph: KnowledgeGraph,
    frontend_root: Path,
    changed_files: set[str] | None = None,
) -> tuple[KnowledgeGraph, SymbolTable]:
    """Parse all TypeScript files in the graph and extract symbol nodes.

    Iterates over File nodes with frontend/ prefix in the graph (created by
    walk_ts_repo), parses each .ts/.tsx file via tree-sitter-typescript,
    extracts symbols, adds nodes + DEFINES edges, and builds a SymbolTable.

    Uses two grammars: TSX for .tsx files, TypeScript for .ts files.

    Args:
        graph: KnowledgeGraph pre-populated with frontend/ File/Folder nodes.
        frontend_root: Absolute path to the Frontend repository root.
        changed_files: When provided, only parse files in this set (incremental mode).
            When None, parse all files (full build, backward compatible).

    Returns:
        Tuple of (enriched KnowledgeGraph, SymbolTable).
    """
    symbol_table = SymbolTable()
    tsx_parser = Parser(TSX_LANGUAGE)
    ts_parser_obj = Parser(TS_LANGUAGE)

    for node in list(graph.iter_nodes()):  # snapshot: loop adds nodes
        if node.kind != NodeKind.FILE:
            continue
        if not node.file_path.startswith("frontend/"):
            continue
        if Path(node.file_path).suffix not in _TS_EXTENSIONS:
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue

        file_path = node.file_path  # e.g. "frontend/packages/app/src/foo.ts"
        real_path = frontend_root / file_path.removeprefix("frontend/")

        # Read file bytes
        try:
            source = real_path.read_bytes()
        except OSError:
            continue

        # Select grammar based on file extension
        if Path(file_path).suffix in _TS_GRAMMAR_EXTENSIONS:
            tree = ts_parser_obj.parse(source)
        else:
            tree = tsx_parser.parse(source)
        PARSED[file_path] = (source, tree)

        # A parse error drops only the top-level statement it sits in (an ERROR node), not the file: the grammar
        # fails on some valid TS (newline-separated call signatures in type literals), which used to hide whole
        # modules. The File node says so, for `check` and for anyone wondering why a definition is missing.
        if tree.root_node.has_error:
            node.metadata = {**(node.metadata or {}), "parse_error": True}

        # Extract symbols and DEFINES edges
        symbol_nodes, defines_edges = _extract_ts_symbols(tree, source, file_path)

        for sym_node in symbol_nodes:
            graph.add_node(sym_node)
            symbol_table.add(sym_node)
        for edge in defines_edges:
            graph.add_edge(edge)

        # Collect import metadata and store on File node
        imports = _extract_imports(tree, source)
        if imports:
            if node.metadata is None:
                node.metadata = {}
            node.metadata["imports"] = imports

    return graph, symbol_table


def _extract_ts_symbols(
    tree: Any,
    source: bytes,
    file_path: str,
) -> tuple[list[Node], list[Edge]]:
    """Extract all symbol nodes and DEFINES edges from a parsed TS tree."""
    nodes: list[Node] = []
    edges: list[Edge] = []
    file_name = Path(file_path).name
    file_node_id = f"{file_path}:{file_name}:File"

    for child in tree.root_node.children:
        if child.type == "ERROR":
            continue
        exported = False
        default_export = False
        actual = child

        # Unwrap export_statement to get the actual declaration
        if child.type == "export_statement":
            exported = True
            default_export = any(c.type == "default" for c in child.children)
            found_decl = False
            for sub in child.children:
                if sub.type in _DECLARATION_TYPES:
                    actual = sub
                    found_decl = True
                    break
            if not found_decl:
                continue  # Re-export or bare export -- skip

        meta_base: dict[str, Any] = {
            "exported": exported,
            "default_export": default_export,
            "repo": "fe",
        }

        if actual.type in ("function_declaration", "generator_function_declaration"):
            func_node = _build_function_node(actual, source, file_path, meta_base)
            if func_node:
                nodes.append(func_node)
                edges.append(Edge(source_id=file_node_id, target_id=func_node.id, type=EdgeType.DEFINES))
                body = actual.child_by_field_name("body")
                # RENDERS edges for Component nodes
                if func_node.kind == NodeKind.COMPONENT:
                    edges.extend(_extract_renders_edges(body, func_node.id, file_path))
                # Hook call edges for Component and Hook nodes
                if func_node.kind in (NodeKind.COMPONENT, NodeKind.HOOK):
                    edges.extend(_extract_hook_calls(body, func_node.id, file_path))

        elif actual.type in ("class_declaration", "abstract_class_declaration"):
            cls_node, methods, method_edges = _build_class_node(actual, source, file_path, meta_base)
            if cls_node:
                nodes.append(cls_node)
                edges.append(Edge(source_id=file_node_id, target_id=cls_node.id, type=EdgeType.DEFINES))
                nodes.extend(methods)
                edges.extend(method_edges)

        elif actual.type == "interface_declaration":
            iface_node = _build_interface_node(actual, source, file_path, meta_base)
            if iface_node:
                nodes.append(iface_node)
                edges.append(Edge(source_id=file_node_id, target_id=iface_node.id, type=EdgeType.DEFINES))

        elif actual.type == "type_alias_declaration":
            type_node = _build_type_alias_node(actual, source, file_path, meta_base)
            if type_node:
                nodes.append(type_node)
                edges.append(Edge(source_id=file_node_id, target_id=type_node.id, type=EdgeType.DEFINES))

        elif actual.type == "enum_declaration":
            enum_node = _build_enum_node(actual, source, file_path, meta_base)
            if enum_node:
                nodes.append(enum_node)
                edges.append(Edge(source_id=file_node_id, target_id=enum_node.id, type=EdgeType.DEFINES))

        elif actual.type == "lexical_declaration":
            # Only process const declarations (not let/var)
            is_const = any(c.type == "const" for c in actual.children)
            if not is_const:
                continue
            lexical_nodes, lexical_edges = _handle_lexical_declaration(
                actual, source, file_path, file_node_id, meta_base
            )
            nodes.extend(lexical_nodes)
            edges.extend(lexical_edges)

    return nodes, edges


def _build_function_node(
    func_node: Any,
    source: bytes,
    file_path: str,
    meta_base: dict[str, Any],
) -> Node | None:
    """Build a Function/Component/Hook node from a function_declaration."""
    name_node = func_node.child_by_field_name("name")
    if not name_node:
        return None
    name = name_node.text.decode("utf-8", errors="replace")
    start_line = func_node.start_point[0] + 1
    end_line = func_node.end_point[0] + 1
    is_async = any(c.type == "async" for c in func_node.children)

    params_node = func_node.child_by_field_name("parameters")
    parameters = params_node.text.decode("utf-8", errors="replace") if params_node else None

    src = _capture_source(func_node, source)
    qname = f"{file_path}:{name}"

    # Determine kind: Hook > Component > Function
    body = func_node.child_by_field_name("body")
    if _is_hook_name(name):
        kind = NodeKind.HOOK
    elif _has_jsx_return(body):
        kind = NodeKind.COMPONENT
    else:
        kind = NodeKind.FUNCTION

    metadata = dict(meta_base)
    _add_layer_metadata(metadata, file_path)

    return Node(
        id=f"{file_path}:{name}:{kind}",
        name=name,
        kind=kind,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        qualified_name=qname,
        parameters=parameters,
        is_async=is_async,
        source=src,
        metadata=metadata,
    )


def _build_class_node(
    cls_node: Any,
    source: bytes,
    file_path: str,
    meta_base: dict[str, Any],
) -> tuple[Node | None, list[Node], list[Edge]]:
    """Build a Class node plus its Method nodes."""
    name_node = cls_node.child_by_field_name("name")
    if not name_node:
        return None, [], []
    cls_name = name_node.text.decode("utf-8", errors="replace")
    start_line = cls_node.start_point[0] + 1
    end_line = cls_node.end_point[0] + 1
    src = _capture_source(cls_node, source)
    qname = f"{file_path}:{cls_name}"

    metadata = dict(meta_base)
    _add_layer_metadata(metadata, file_path)

    cls_node_obj = Node(
        id=f"{file_path}:{cls_name}:{NodeKind.CLASS}",
        name=cls_name,
        kind=NodeKind.CLASS,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        qualified_name=qname,
        source=src,
        metadata=metadata,
    )

    # Extract methods from class body
    methods: list[Node] = []
    method_edges: list[Edge] = []
    body_node = cls_node.child_by_field_name("body")
    if body_node:
        for member in body_node.children:
            if member.type == "method_definition":
                method = _build_method_node(member, source, file_path, cls_name, meta_base)
                if method:
                    methods.append(method)
                    method_edges.append(
                        Edge(source_id=cls_node_obj.id, target_id=method.id, type=EdgeType.DEFINES)
                    )

    return cls_node_obj, methods, method_edges


def _build_method_node(
    method_node: Any,
    source: bytes,
    file_path: str,
    class_name: str,
    meta_base: dict[str, Any],
) -> Node | None:
    """Build a Method node from a method_definition inside a class."""
    name_node = method_node.child_by_field_name("name")
    if not name_node:
        return None
    method_name = name_node.text.decode("utf-8", errors="replace")
    qualified_method_name = f"{class_name}.{method_name}"
    start_line = method_node.start_point[0] + 1
    end_line = method_node.end_point[0] + 1
    is_async = any(c.type == "async" for c in method_node.children)
    is_static = any(c.type == "static" for c in method_node.children)

    params_node = method_node.child_by_field_name("parameters")
    parameters = params_node.text.decode("utf-8", errors="replace") if params_node else None

    src = _capture_source(method_node, source)
    qname = f"{file_path}:{qualified_method_name}"

    method_meta = dict(meta_base)
    method_meta["is_static"] = is_static
    _add_layer_metadata(method_meta, file_path)

    return Node(
        id=f"{file_path}:{qualified_method_name}:{NodeKind.METHOD}",
        name=method_name,
        kind=NodeKind.METHOD,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        qualified_name=qname,
        parameters=parameters,
        is_async=is_async,
        source=src,
        metadata=method_meta,
    )


def _build_interface_node(
    iface_node: Any,
    source: bytes,
    file_path: str,
    meta_base: dict[str, Any],
) -> Node | None:
    """Build an Interface node from an interface_declaration."""
    name_node = iface_node.child_by_field_name("name")
    if not name_node:
        return None
    name = name_node.text.decode("utf-8", errors="replace")
    start_line = iface_node.start_point[0] + 1
    end_line = iface_node.end_point[0] + 1
    # Always capture full source for interfaces (typically short type definitions)
    src = source[iface_node.start_byte : iface_node.end_byte].decode("utf-8", errors="replace")
    qname = f"{file_path}:{name}"

    metadata = dict(meta_base)
    _add_layer_metadata(metadata, file_path)

    return Node(
        id=f"{file_path}:{name}:{NodeKind.INTERFACE}",
        name=name,
        kind=NodeKind.INTERFACE,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        qualified_name=qname,
        source=src,
        metadata=metadata,
    )


def _build_type_alias_node(
    type_node: Any,
    source: bytes,
    file_path: str,
    meta_base: dict[str, Any],
) -> Node | None:
    """Build a TypeAlias node from a type_alias_declaration."""
    name_node = type_node.child_by_field_name("name")
    if not name_node:
        return None
    name = name_node.text.decode("utf-8", errors="replace")
    start_line = type_node.start_point[0] + 1
    end_line = type_node.end_point[0] + 1
    # Always capture full source for type aliases (typically short)
    src = source[type_node.start_byte : type_node.end_byte].decode("utf-8", errors="replace")
    qname = f"{file_path}:{name}"

    metadata = dict(meta_base)
    _add_layer_metadata(metadata, file_path)

    return Node(
        id=f"{file_path}:{name}:{NodeKind.TYPE_ALIAS}",
        name=name,
        kind=NodeKind.TYPE_ALIAS,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        qualified_name=qname,
        source=src,
        metadata=metadata,
    )


def _build_enum_node(
    enum_node: Any,
    source: bytes,
    file_path: str,
    meta_base: dict[str, Any],
) -> Node | None:
    """Build an Enum node from an enum_declaration."""
    name_node = enum_node.child_by_field_name("name")
    if not name_node:
        return None
    name = name_node.text.decode("utf-8", errors="replace")
    start_line = enum_node.start_point[0] + 1
    end_line = enum_node.end_point[0] + 1
    # Always capture full source for enums
    src = source[enum_node.start_byte : enum_node.end_byte].decode("utf-8", errors="replace")
    qname = f"{file_path}:{name}"

    metadata = dict(meta_base)
    _add_layer_metadata(metadata, file_path)

    return Node(
        id=f"{file_path}:{name}:{NodeKind.ENUM}",
        name=name,
        kind=NodeKind.ENUM,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        qualified_name=qname,
        source=src,
        metadata=metadata,
    )


def _handle_lexical_declaration(
    lexical_node: Any,
    source: bytes,
    file_path: str,
    file_node_id: str,
    meta_base: dict[str, Any],
) -> tuple[list[Node], list[Edge]]:
    """Handle a const declaration: arrow functions, call_expression wrappers, and ALL_CAPS constants."""
    nodes: list[Node] = []
    edges: list[Edge] = []

    for var_decl in lexical_node.named_children:
        if var_decl.type != "variable_declarator":
            continue

        name_node = var_decl.child_by_field_name("name")
        value_node = var_decl.child_by_field_name("value")
        if not name_node:
            continue

        name = name_node.text.decode("utf-8", errors="replace")
        value_node = unwrap_expression(value_node)

        if value_node and value_node.type in ("arrow_function", "function_expression", "generator_function"):
            # Arrow function -> Function/Component/Hook node
            start_line = lexical_node.start_point[0] + 1
            end_line = lexical_node.end_point[0] + 1
            is_async = any(c.type == "async" for c in value_node.children)
            params_node = value_node.child_by_field_name("parameters")
            parameters = params_node.text.decode("utf-8", errors="replace") if params_node else None
            src = _capture_source(lexical_node, source)
            qname = f"{file_path}:{name}"

            # Determine kind: Hook > Component > Function
            body = value_node.child_by_field_name("body")
            if _is_hook_name(name):
                kind = NodeKind.HOOK
            elif _has_jsx_return(body):
                kind = NodeKind.COMPONENT
            else:
                kind = NodeKind.FUNCTION

            metadata = dict(meta_base)
            _add_layer_metadata(metadata, file_path)

            func_node = Node(
                id=f"{file_path}:{name}:{kind}",
                name=name,
                kind=kind,
                file_path=file_path,
                start_line=start_line,
                end_line=end_line,
                qualified_name=qname,
                parameters=parameters,
                is_async=is_async,
                source=src,
                metadata=metadata,
            )
            nodes.append(func_node)
            edges.append(Edge(source_id=file_node_id, target_id=func_node.id, type=EdgeType.DEFINES))
            # RENDERS edges for Component nodes (arrow functions)
            if kind == NodeKind.COMPONENT:
                edges.extend(_extract_renders_edges(body, func_node.id, file_path))
            # Hook call edges for Component and Hook nodes
            if kind in (NodeKind.COMPONENT, NodeKind.HOOK):
                edges.extend(_extract_hook_calls(body, func_node.id, file_path))

        elif (
            value_node
            and value_node.type == "call_expression"
            and _get_wrapper_name(value_node.child_by_field_name("function"))
        ):
            # memo()/forwardRef() wrappers (other call-valued consts fall through to the Constant branch)
            callee = value_node.child_by_field_name("function")
            wrapper_name = _get_wrapper_name(callee)
            if wrapper_name:
                args_node = value_node.child_by_field_name("arguments")
                inner_func = _find_inner_function(args_node)

                # Determine kind based on inner function
                if inner_func and _has_jsx_return(inner_func.child_by_field_name("body")):
                    kind = NodeKind.COMPONENT
                elif _is_hook_name(name):
                    kind = NodeKind.HOOK
                else:
                    kind = NodeKind.FUNCTION

                start_line = lexical_node.start_point[0] + 1
                end_line = lexical_node.end_point[0] + 1
                src = _capture_source(lexical_node, source)
                qname = f"{file_path}:{name}"

                # Extract params from inner function if available
                parameters = None
                if inner_func:
                    params_node = inner_func.child_by_field_name("parameters")
                    parameters = params_node.text.decode("utf-8", errors="replace") if params_node else None

                metadata = dict(meta_base)
                metadata["wrapper"] = wrapper_name
                _add_layer_metadata(metadata, file_path)

                new_node = Node(
                    id=f"{file_path}:{name}:{kind}",
                    name=name,
                    kind=kind,
                    file_path=file_path,
                    start_line=start_line,
                    end_line=end_line,
                    qualified_name=qname,
                    parameters=parameters,
                    source=src,
                    metadata=metadata,
                )
                nodes.append(new_node)
                edges.append(Edge(source_id=file_node_id, target_id=new_node.id, type=EdgeType.DEFINES))

                # Create CALLS edge from const binding to wrapper function
                callee_text = callee.text.decode("utf-8", errors="replace") if callee else wrapper_name
                wrapper_target_id = f"{file_path}:{callee_text}:Function"
                edges.append(
                    Edge(
                        source_id=new_node.id,
                        target_id=wrapper_target_id,
                        type=EdgeType.CALLS,
                        metadata={"wrapper": wrapper_name, "resolution_tier": "same_file"},
                    )
                )
                # RENDERS and hook call edges for Component/Hook nodes (memo/forwardRef wrappers)
                if inner_func and kind in (NodeKind.COMPONENT, NodeKind.HOOK):
                    inner_body = inner_func.child_by_field_name("body")
                    if kind == NodeKind.COMPONENT:
                        edges.extend(_extract_renders_edges(inner_body, new_node.id, file_path))
                    edges.extend(_extract_hook_calls(inner_body, new_node.id, file_path))

        elif name_node and name_node.type == "identifier" and (_CONSTANT_RE.match(name) or meta_base.get("exported")):
            # ALL_CAPS or exported const -> Constant node
            start_line = lexical_node.start_point[0] + 1
            end_line = lexical_node.end_point[0] + 1
            src = source[lexical_node.start_byte : lexical_node.end_byte].decode("utf-8", errors="replace")
            qname = f"{file_path}:{name}"

            metadata = dict(meta_base)
            _add_layer_metadata(metadata, file_path)

            const_node = Node(
                id=f"{file_path}:{name}:{NodeKind.CONSTANT}",
                name=name,
                kind=NodeKind.CONSTANT,
                file_path=file_path,
                start_line=start_line,
                end_line=end_line,
                qualified_name=qname,
                source=src,
                metadata=metadata,
            )
            nodes.append(const_node)
            edges.append(Edge(source_id=file_node_id, target_id=const_node.id, type=EdgeType.DEFINES))
        # else: skip regular variable assignments (lowercase, non-arrow, non-wrapper)

    return nodes, edges


_TRANSPARENT_EXPRESSIONS = frozenset(
    {"as_expression", "satisfies_expression", "parenthesized_expression", "non_null_expression", "type_assertion"}
)


def unwrap_expression(node: Any) -> Any:
    """The expression inside ``(x)``, ``x as T``, ``x satisfies T``, ``x!`` and ``<T>x`` (type-only wrappers)."""
    while node is not None and node.type in _TRANSPARENT_EXPRESSIONS:
        inner = [c for c in node.named_children if c.type not in ("type_arguments", "comment")]
        if not inner:
            break
        node = inner[-1] if node.type == "type_assertion" else inner[0]
    return node


def _capture_source(node: Any, source: bytes) -> str:
    """Capture source for a symbol node per the 10-line rule.

    Symbols <= 10 lines get full source body.
    Symbols > 10 lines get just the first line (signature).
    """
    total_lines = node.end_point[0] - node.start_point[0] + 1
    full_source = source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    if total_lines <= _FULL_BODY_MAX_LINES:
        return full_source

    # For longer symbols, return just the first line (signature)
    first_line_end = full_source.find("\n")
    if first_line_end == -1:
        return full_source
    return full_source[:first_line_end]


def _extract_imports(tree: Any, source: bytes) -> list[dict[str, Any]]:
    """Extract import metadata from a TS file for downstream Phase 38.

    Returns a list of dicts with keys: source, specifiers, type_only.
    """
    imports: list[dict[str, Any]] = []

    for child in tree.root_node.children:
        if child.type in ("lexical_declaration", "variable_declaration"):
            imports.extend(_extract_require(child))
            continue
        if child.type != "import_statement":
            continue

        # Detect statement-level type import: import type { ... } from '...'
        stmt_type_only = any(c.type == "type" for c in child.children)

        # Extract source module path
        source_node = child.child_by_field_name("source")
        if not source_node:
            continue
        module_path = source_node.text.decode("utf-8", errors="replace").strip("'\"")

        # Extract specifiers
        specifiers: list[dict[str, Any]] = []
        for sub in child.children:
            if sub.type == "import_clause":
                for clause_child in sub.children:
                    if clause_child.type == "named_imports":
                        for spec in clause_child.children:
                            if spec.type == "import_specifier":
                                spec_name_node = spec.child_by_field_name("name")
                                if spec_name_node:
                                    spec_name = spec_name_node.text.decode("utf-8", errors="replace")
                                    # Per-specifier type import: import { type Foo } from '...'
                                    spec_type_only = any(sc.type == "type" for sc in spec.children)
                                    specifiers.append({
                                        "name": spec_name,
                                        "type_only": stmt_type_only or spec_type_only,
                                    })
                    elif clause_child.type == "identifier":
                        # Default import: import Foo from '...'
                        spec_name = clause_child.text.decode("utf-8", errors="replace")
                        specifiers.append({
                            "name": spec_name,
                            "type_only": stmt_type_only,
                        })
                    elif clause_child.type == "namespace_import":
                        # Star import: import * as Foo from '...'
                        for ns_child in clause_child.children:
                            if ns_child.type == "identifier":
                                spec_name = ns_child.text.decode("utf-8", errors="replace")
                                specifiers.append({
                                    "name": f"* as {spec_name}",
                                    "type_only": stmt_type_only,
                                })

        imports.append({
            "source": module_path,
            "specifiers": specifiers,
            "type_only": stmt_type_only,
        })

    return imports


def _extract_require(decl: Any) -> list[dict[str, Any]]:
    """CommonJS imports from a top-level declaration: ``const x = require('./m')`` / ``const { a, b } = require('./m')``."""
    out: list[dict[str, Any]] = []
    for d in decl.children:
        if d.type != "variable_declarator":
            continue
        value = d.child_by_field_name("value")
        if value is None or value.type != "call_expression":
            continue
        fn = value.child_by_field_name("function")
        args = value.child_by_field_name("arguments")
        if fn is None or fn.text != b"require" or args is None:
            continue
        strings = [a for a in args.children if a.type == "string"]
        if len(strings) != 1:
            continue
        module_path = strings[0].text.decode("utf-8", errors="replace").strip("'\"`")
        name = d.child_by_field_name("name")
        specifiers: list[dict[str, Any]] = []
        if name is not None and name.type == "identifier":
            specifiers.append({"name": name.text.decode("utf-8", errors="replace"), "type_only": False})
        elif name is not None and name.type == "object_pattern":
            for p in name.children:
                key = p if p.type == "shorthand_property_identifier_pattern" else p.child_by_field_name("key") if p.type == "pair_pattern" else None
                if key is not None:
                    specifiers.append({"name": key.text.decode("utf-8", errors="replace"), "type_only": False})
        out.append({"source": module_path, "specifiers": specifiers, "type_only": False})
    return out
