"""Parse TypeScript/TSX files via tree-sitter, extract symbol nodes, build SymbolTable.

Pipeline stage: takes a KnowledgeGraph with frontend/-prefixed File nodes,
returns it enriched with Function/Class/Method/Interface/TypeAlias/Constant/Enum/
Component/Hook nodes and DEFINES/CALLS edges.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

from tree_sitter import Language, Parser, Query, QueryCursor, Tree
from tree_sitter_typescript import language_tsx, language_typescript

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.source import read_source
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import _TS_EXTENSIONS
from pipeline.ts_files import frontend_files
from pipeline.ts_recover import parse_ts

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
_FUNCTION_VALUES = frozenset({"arrow_function", "function_expression", "generator_function"})
_CLASS_TYPES = frozenset({"class_declaration", "abstract_class_declaration"})
_VALUE_HOLDERS = frozenset({"variable_declarator", "public_field_definition", "pair"})  # may hold a function
_NAMED_HOLDERS = _CLASS_TYPES | _VALUE_HOLDERS | {"function_declaration", "generator_function_declaration", "method_definition"}
_FUNCTION_NODES = _FUNCTION_VALUES | {"function_declaration", "generator_function_declaration", "method_definition"}
_PLAIN_NAME_RE = re.compile(r"[\w$]+\Z")  # a name that can stand in ``outer.inner``
_DEFINITION_KINDS = frozenset({NodeKind.FUNCTION, NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.CLASS, NodeKind.METHOD})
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

    for node in frontend_files(graph, changed_files):
        file_path = node.file_path
        if Path(file_path).suffix not in _TS_EXTENSIONS:
            continue
        real_path = frontend_root / file_path.removeprefix("frontend/")

        # Read file bytes
        try:
            source = read_source(real_path)
        except OSError:
            continue

        parser = ts_parser_obj if real_path.suffix in _TS_GRAMMAR_EXTENSIONS else tsx_parser
        tree = parse_ts(parser, source)
        PARSED[file_path] = (source, tree)

        _update_file_metadata(node, tree, source)
        symbol_nodes, defines_edges = _extract_ts_symbols(tree, source, file_path)

        for sym_node in symbol_nodes:
            if node.is_test:  # a test file's definitions are tests: dead code keeps them, impact lists them apart
                sym_node.is_test = True
            graph.add_node(sym_node)
            symbol_table.add(sym_node)
        for edge in defines_edges:
            graph.add_edge(edge)

    return graph, symbol_table


def _update_file_metadata(node: Node, tree: Tree, source: bytes) -> None:
    # Valid declarations around a syntax error remain useful. Keep them and
    # expose the partial parse to callers that check the file's completeness.
    if tree.root_node.has_error:
        node.metadata = {**(node.metadata or {}), "parse_error": True}
    imports = _extract_imports(tree, source)
    if imports:
        if node.metadata is None:
            node.metadata = {}
        node.metadata["imports"] = imports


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

    _add_nested_symbols(tree, source, file_path, file_node_id, nodes, edges)
    return nodes, edges


_NESTED_QUERY = """[
  (function_declaration) @definition (generator_function_declaration) @definition
  (class_declaration) @definition (abstract_class_declaration) @definition
  (variable_declarator name: (identifier) value: (_)) @definition
  (object (pair) @definition) (object (method_definition) @definition)
]"""


@functools.cache
def _nested_query(language: Language) -> Query:
    return Query(language, _NESTED_QUERY)


def _add_nested_symbols(tree: Tree, source: bytes, file_path: str, file_id: str, nodes: list[Node], edges: list[Edge]) -> None:
    """Named functions and classes inside a function become symbols of the definition that holds them, named
    ``outer.inner``, with ``nested_in`` as in Python (pipeline/parser.py). One inside unnamed functions only, as in a
    test's callback, belongs to the file and is named ``inner#line``, because a file repeats such names.
    So is a second one of the same name in another block. A function written in the object that a function returns
    (``return { save() {} }``) is one of them, with ``member`` in its metadata."""
    at = {(n.start_line, n.name): n for n in nodes}
    taken = {n.id.rsplit(":", 2)[1] for n in nodes}
    found = QueryCursor(_nested_query(tree.language)).captures(tree.root_node).get("definition", [])
    for node in sorted(found, key=lambda n: n.start_byte):
        function = unwrap_expression(node.child_by_field_name("value")) if node.type in ("variable_declarator", "pair") else node
        if function is None or (function.type not in _FUNCTION_VALUES and function is not node):
            continue
        assert node.parent is not None  # a definition is never the root of the tree
        member = node.parent.type == "object"
        name = _member_name(node) if member else _node_text(node.child_by_field_name("name"))
        inside, owner = _holder(node, at)
        if not inside or name is None or (not member and (node.start_point[0] + 1, name) in at):
            continue
        if member and (owner is None or _holder_of(_returned_by(node.parent), at) is not owner):
            continue
        qual = f"{owner.id.rsplit(':', 2)[1]}.{name}" if owner is not None else f"{name}#{node.start_point[0] + 1}"
        if qual in taken:  # the same name in another block of the same function
            qual = f"{qual}#{node.start_point[0] + 1}"
        taken.add(qual)
        holder_id = owner.id if owner is not None else file_id
        meta = {"exported": False, "default_export": False, "repo": "fe"}
        if function.type in _CLASS_TYPES:
            symbol, methods, method_edges = _build_class_node(node, source, file_path, meta, qual)
        else:
            symbol, methods, method_edges = _nested_function(node, function, name, qual, source, file_path, meta), [], []
        assert symbol is not None  # a definition the query finds has a name
        symbol.metadata = {**(symbol.metadata or {}), "nested_in": holder_id, **({"member": True} if member else {})}
        nodes.extend((symbol, *methods))
        edges.extend((Edge(source_id=holder_id, target_id=symbol.id, type=EdgeType.DEFINES), *method_edges))
        for n in (symbol, *methods):
            at.setdefault((n.start_line, n.name), n)


def _member_name(node: Any) -> str | None:
    """The name of a function in an object literal; None for a computed name, a getter and a setter."""
    key = node.child_by_field_name("key" if node.type == "pair" else "name")
    if key is None or key.type not in ("property_identifier", "string") or any(c.type in ("get", "set") for c in node.children):
        return None
    name = _node_text(key).strip("'\"")
    return name if _PLAIN_NAME_RE.match(name) else None


def _returned_by(node: Any) -> Any:
    """The function that returns this expression as it stands, if one does."""
    while node.parent is not None and node.parent.type in _TRANSPARENT_EXPRESSIONS:
        node = node.parent
    if node.parent is None or node.parent.type == "arrow_function":
        return node.parent
    if node.parent.type != "return_statement":
        return None
    while node is not None and node.type not in _FUNCTION_NODES:
        node = node.parent
    return node


def _holder_of(function: Any, at: dict[tuple[int | None, str], Node]) -> Node | None:
    """The symbol of a function itself: its own name, or the variable, field or property that holds it."""
    while function is not None and (function.type in _FUNCTION_VALUES or function.type in _TRANSPARENT_EXPRESSIONS):
        function = function.parent
    if function is None or function.type not in _NAMED_HOLDERS:
        return None
    name = function.child_by_field_name("key" if function.type == "pair" else "name")
    return at.get((function.start_point[0] + 1, _node_text(name).strip("'\""))) if name is not None else None


def _holder(node: Any, at: dict[tuple[int | None, str], Node]) -> tuple[bool, Node | None]:
    """Whether *node* is inside a function, and the nearest symbol that holds it."""
    inside = False
    while (node := node.parent) is not None:
        if node.type in _FUNCTION_VALUES:
            inside = True
        elif node.type in _NAMED_HOLDERS and (name := node.child_by_field_name("key" if node.type == "pair" else "name")) is not None:
            inside = inside or (node.type not in _VALUE_HOLDERS and node.type not in _CLASS_TYPES)
            holder = at.get((node.start_point[0] + 1, _node_text(name).strip("'\"")))
            if holder is not None and holder.kind in _DEFINITION_KINDS:
                return inside, holder
    return inside, None


def _nested_function(node: Any, function: Any, name: str, qual: str, source: bytes, file_path: str, meta: dict[str, Any]) -> Node:
    params = function.child_by_field_name("parameters") or function.child_by_field_name("parameter")
    _add_layer_metadata(meta, file_path)
    return Node(
        id=f"{file_path}:{qual}:{NodeKind.FUNCTION}",
        name=name,
        kind=NodeKind.FUNCTION,
        file_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        qualified_name=f"{file_path}:{qual}",
        parameters=_node_text(params) if params is not None else None,
        is_async=any(c.type == "async" for c in function.children),
        source=_capture_source(node, source),
        metadata=meta,
    )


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
    qual: str | None = None,
) -> tuple[Node | None, list[Node], list[Edge]]:
    """Build a Class node plus its Method nodes. ``qual`` is the qualified name of a class inside a function."""
    name_node = cls_node.child_by_field_name("name")
    if not name_node:
        return None, [], []
    bare_name = name_node.text.decode("utf-8", errors="replace")
    cls_name = qual or bare_name
    start_line = cls_node.start_point[0] + 1
    end_line = cls_node.end_point[0] + 1
    src = _capture_source(cls_node, source)
    qname = f"{file_path}:{cls_name}"

    metadata = dict(meta_base)
    _add_layer_metadata(metadata, file_path)

    cls_node_obj = Node(
        id=f"{file_path}:{cls_name}:{NodeKind.CLASS}",
        name=bare_name,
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
            if member.type == "method_definition" or _field_function(member) is not None:
                method = _build_method_node(member, source, file_path, cls_name, meta_base)
                if method:
                    methods.append(method)
                    method_edges.append(
                        Edge(source_id=cls_node_obj.id, target_id=method.id, type=EdgeType.DEFINES)
                    )

    return cls_node_obj, methods, method_edges


def _field_function(member: Any) -> Any:
    """The function a class field holds (``load = async () => {...}``), or None."""
    value = unwrap_expression(member.child_by_field_name("value")) if member.type == "public_field_definition" else None
    return value if value is not None and value.type in _FUNCTION_VALUES else None


def _build_method_node(
    method_node: Any,
    source: bytes,
    file_path: str,
    class_name: str,
    meta_base: dict[str, Any],
) -> Node | None:
    """Build a Method node from a method_definition, or a field that holds a function, inside a class."""
    name_node = method_node.child_by_field_name("name")
    if not name_node:
        return None
    method_name = name_node.text.decode("utf-8", errors="replace")
    qualified_method_name = f"{class_name}.{method_name}"
    start_line = method_node.start_point[0] + 1
    end_line = method_node.end_point[0] + 1
    function = _field_function(method_node) or method_node
    is_async = any(c.type == "async" for c in function.children)
    is_static = any(c.type == "static" for c in method_node.children)

    params_node = function.child_by_field_name("parameters") or function.child_by_field_name("parameter")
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


def declared_method(member: Any, source: bytes, owner: Node) -> Node:
    """The Method node of a member that is a function by its declaration alone: a field with a function type
    (``get!: Handler``) or a method of an interface."""
    meta = {k: v for k, v in (owner.metadata or {}).items() if k in ("exported", "default_export")}
    node = _build_method_node(member, source, owner.file_path, owner.name, meta)
    assert node is not None and node.metadata is not None  # a field always has a name
    node.is_test = owner.is_test
    if _field_function(member) is None:
        node.metadata["dead_code_root"] = "alive_declared: its code is written elsewhere"
    return node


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

        if value_node and value_node.type in _FUNCTION_VALUES:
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

    Returns a list of dicts with keys: source, specifiers, type_only; ``reexport`` marks ``export ... from`` and
    ``deferred`` marks ``import(...)``, which runs only when the code around it does.
    """
    imports: list[dict[str, Any]] = []
    own_require = replaces_require(tree.root_node)

    for child in tree.root_node.children:
        if child.type in ("lexical_declaration", "variable_declaration"):
            imports.extend([] if own_require else _extract_require(child))
            continue
        if child.type == "export_statement" and (reexport := _extract_reexport(child)) is not None:
            imports.append(reexport)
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

    if b"import" in source:
        imports.extend(_extract_dynamic_imports(tree))
    return imports


def _extract_reexport(stmt: Any) -> dict[str, Any] | None:
    """``export { a, b as c } from './m'``, ``export * from './m'`` or ``export * as ns from './m'``."""
    module = stmt.child_by_field_name("source")
    if module is None:
        return None
    type_only = any(c.type == "type" for c in stmt.children)
    specifiers = [
        {"name": _node_text(spec.child_by_field_name("name")), "type_only": type_only or any(c.type == "type" for c in spec.children)}
        for clause in stmt.named_children
        if clause.type == "export_clause"
        for spec in clause.named_children
        if spec.type == "export_specifier"
    ]
    return {"source": _node_text(module).strip("'\""), "specifiers": specifiers, "type_only": type_only, "reexport": True}


@functools.cache
def _import_query(language: Language) -> Query:
    return Query(language, "(call_expression function: (import)) @call")


def _extract_dynamic_imports(tree: Tree) -> list[dict[str, Any]]:
    """Every ``import('./m')`` with a fixed specifier, and the names ``const { a } = await import('./m')`` takes."""
    out: list[dict[str, Any]] = []
    calls = QueryCursor(_import_query(tree.language)).captures(tree.root_node).get("call", [])
    for node in sorted(calls, key=lambda n: n.start_byte):
        parent, arguments = node.parent, node.child_by_field_name("arguments")
        module = next(iter(arguments.named_children), None) if arguments is not None else None
        if parent is None or module is None or module.type not in ("string", "template_string") or any(c.type == "template_substitution" for c in module.children):
            continue
        holder = parent.parent if parent.type == "await_expression" else None
        pattern = holder.child_by_field_name("name") if holder is not None and holder.type == "variable_declarator" else None
        specifiers = _pattern_specifiers(pattern) if pattern is not None else []
        out.append(
            {"source": _node_text(module).strip("'\"`"), "specifiers": specifiers, "type_only": False, "deferred": True, "loaded_by": "import"}
        )
    return out


def _pattern_specifiers(pattern: Any) -> list[dict[str, Any]]:
    """The names ``{ a, b: c }`` takes from a module: ``a`` and ``b``."""
    specifiers: list[dict[str, Any]] = []
    for p in pattern.children if pattern.type == "object_pattern" else ():
        key = p if p.type == "shorthand_property_identifier_pattern" else p.child_by_field_name("key") if p.type == "pair_pattern" else None
        if key is not None:
            specifiers.append({"name": _node_text(key), "type_only": False})
    return specifiers


def _node_text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace")


_NODE_MODULE = ("module", "node:module")


def replaces_require(root: Any) -> bool:
    """Whether a file has its own top-level ``require``, which then loads no module. One made by Node's
    ``createRequire`` (node:module) does load."""
    loaders: set[str] = set()
    own = False
    for child in root.named_children:
        decl = child.child_by_field_name("declaration") if child.type == "export_statement" else child
        if decl is None:
            continue
        if decl.type == "import_statement":
            source = decl.child_by_field_name("source")
            from_node = source is not None and _node_text(source).strip("'\"") in _NODE_MODULE
            names = [s for clause in decl.named_children if clause.type == "import_clause" for s in _specifiers_of(clause)]
            for name, local in names if from_node else ():
                loaders.add(local if name == "createRequire" else f"{local}.createRequire")
            own |= any(local == "require" for _name, local in names)
        elif decl.type in ("lexical_declaration", "variable_declaration"):
            for d in decl.named_children:
                if d.type != "variable_declarator":
                    continue
                value = d.child_by_field_name("value")
                call = value.named_children[0] if value is not None and value.type == "await_expression" else value
                made_by = call.child_by_field_name("function") if call is not None and call.type == "call_expression" else None
                names = _bound_names(d.child_by_field_name("name"))
                if made_by is not None and _loads_node_module(call, made_by):
                    for name, local in names:
                        loaders.add(local if name == "createRequire" else f"{local}.createRequire")
                own |= any(local == "require" for _name, local in names) and (made_by is None or _node_text(made_by) not in loaders)
        elif decl.type in ("function_declaration", "generator_function_declaration", "class_declaration"):
            name = decl.child_by_field_name("name")
            own |= name is not None and _node_text(name) == "require"
    return own


def _loads_node_module(call: Any, function: Any) -> bool:
    """``require("node:module")`` or ``import("node:module")``."""
    arguments = call.child_by_field_name("arguments")
    first = next(iter(arguments.named_children), None) if arguments is not None else None
    return _node_text(function) in ("require", "import") and first is not None and _node_text(first).strip("'\"") in _NODE_MODULE


def _bound_names(pattern: Any, name: str = "") -> list[tuple[str, str]]:
    """(property, local name) of every name a declaration's left side binds, however deep in a pattern."""
    if pattern is None:
        return []
    if pattern.type in ("identifier", "shorthand_property_identifier_pattern"):
        return [(name or _node_text(pattern), _node_text(pattern))]
    if pattern.type == "pair_pattern":
        return _bound_names(pattern.child_by_field_name("value"), _node_text(pattern.child_by_field_name("key")))
    if pattern.type in ("assignment_pattern", "object_assignment_pattern"):  # ``a = 1``: the right side binds nothing
        return _bound_names(pattern.child_by_field_name("left"), name)
    if pattern.type in ("object_pattern", "array_pattern", "rest_pattern"):
        return [bound for p in pattern.named_children for bound in _bound_names(p)]
    return []


def _specifiers_of(clause: Any) -> list[tuple[str, str]]:
    """(exported name, local name) of what an import clause binds."""
    out: list[tuple[str, str]] = []
    for c in clause.named_children:
        if c.type == "identifier":
            out.append(("default", _node_text(c)))
        elif c.type == "namespace_import":
            out += [("*", _node_text(i)) for i in c.named_children if i.type == "identifier"]
        elif c.type == "named_imports":
            for s in c.named_children:
                name, alias = s.child_by_field_name("name"), s.child_by_field_name("alias")
                if name is not None:
                    out.append((_node_text(name), _node_text(alias or name)))
    return out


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
        elif name is not None:
            specifiers.extend(_pattern_specifiers(name))
        out.append({"source": module_path, "specifiers": specifiers, "type_only": False, "loaded_by": "require"})
    return out
