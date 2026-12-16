"""Extract call expressions and resolve them to CALLS edges via 4-tier resolution.

Pipeline stage: takes a KnowledgeGraph enriched with IMPORTS edges (Phase 4),
extracts call expressions from function/method bodies via tree-sitter, resolves
each through a tiered strategy, and creates CALLS edges with confidence scoring.

Resolution tiers (first match wins):
  1. Same-file   (1.0) -- call name matches a symbol defined in the same file
  2. Import-resolved (1.0) -- call name was imported into this file
  3. Receiver method (0.8) -- self.method(), self.client.method(), obj.method()
  4. Global fuzzy (0.5) -- unique name match across the codebase (blocklist applied)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.constants import BUILTIN_BLOCKLIST, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.parse_cache import cached_parse
from pipeline.symbol_table import SymbolTable

logger = logging.getLogger(__name__)

PY_LANGUAGE = Language(tree_sitter_python.language())

# Regex to extract type annotation from __init__ parameter: `name: SomeType`
_PARAM_TYPE_RE = re.compile(r"(\w+)\s*:\s*([A-Za-z_]\w*)")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class RawCall:
    """A single call expression extracted from a function/method body."""

    caller_node_id: str  # Node ID of enclosing function/method
    caller_file: str  # file_path of source file
    call_name: str  # Resolved callable name
    call_line: int  # 1-indexed source line
    call_type: str  # "simple", "self_method", "self_attr_method", "attribute"
    arg_count: int  # Number of arguments at the call site
    receiver: str | None  # For attribute calls: object name
    attr_chain: list[str] | None  # For self.client.method: ["client", "method"]
    enclosing_class_id: str | None  # If inside a method, the class node ID
    via_alias: str | None = None  # Local alias the call went through (``f = obj.m; f()``)
    local_names: frozenset[str] = frozenset()  # Names bound in the caller's own scope (not by import)
    local_imports: frozenset[str] = frozenset()  # Names bound by imports inside the caller
    receiver_hint: tuple[str, str] | None = None  # (how, type text) known for ``receiver``
    file_defs: frozenset[str] = frozenset()  # Non-method def/class names anywhere in the file, never imported there


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def trace_calls(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    repo_path: Path,
    changed_files: set[str] | None = None,
) -> KnowledgeGraph:
    """Extract call expressions and create CALLS edges.

    Args:
        graph: KnowledgeGraph with nodes + IMPORTS edges from Phases 2-4.
        symbol_table: SymbolTable mapping qualified_name -> Node.
        repo_path: Absolute path to the repository root.

    Returns:
        The same KnowledgeGraph enriched with CALLS edges.
    """
    # Pass 1: Build lookup indexes
    same_file_index = _build_same_file_index(graph)
    import_name_index = _build_import_name_index(graph)
    class_method_index = _build_class_method_index(graph)
    name_to_nodes = _build_name_to_nodes_index(graph)
    module_import_names = _build_module_import_names(graph)
    classes = _ClassResolver(graph, import_name_index, same_file_index, class_method_index)

    # Pass 1b: Extract raw calls from all files
    parser = Parser(PY_LANGUAGE)
    raw_calls: list[RawCall] = []

    for file_node in graph.iter_nodes():
        if file_node.kind != NodeKind.FILE or not file_node.file_path.endswith(".py"):
            continue
        if changed_files is not None and file_node.file_path not in changed_files:
            continue
        calls = _extract_calls_from_file(file_node.file_path, graph, repo_path, parser)
        raw_calls.extend(calls)

    # Pass 2: Resolve each call through 4 tiers
    stats = _ResolutionStats()
    for call in raw_calls:
        edge = _resolve_call(
            call,
            same_file_index,
            import_name_index,
            class_method_index,
            name_to_nodes,
            graph,
            stats,
            module_import_names,
            classes,
        )
        if edge is not None:
            graph.add_edge(edge)

    logger.info(
        "Call tracing complete: %d calls extracted, %d resolved (same_file=%d, import_resolved=%d, receiver_method=%d, global_fuzzy=%d), %d recursive self-calls, %d bare names bound locally or to an external import, %d skipped",
        stats.total,
        stats.resolved,
        stats.same_file,
        stats.import_resolved,
        stats.receiver_method,
        stats.global_fuzzy,
        stats.self_calls,
        stats.scope_bound,
        stats.skipped,
    )

    return graph


# ---------------------------------------------------------------------------
# Stats tracking
# ---------------------------------------------------------------------------


@dataclass
class _ResolutionStats:
    total: int = 0
    resolved: int = 0
    same_file: int = 0
    import_resolved: int = 0
    receiver_method: int = 0
    global_fuzzy: int = 0
    self_calls: int = 0
    scope_bound: int = 0
    skipped: int = 0


# ---------------------------------------------------------------------------
# Index builders
# ---------------------------------------------------------------------------


def _build_same_file_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, symbol_name) -> node_id for same-file resolution.

    Only module-scope names are indexed: a bare call ``foo()`` can bind to a
    module-level function or class, never to a method (``Cls.foo`` is only
    reachable through an attribute, e.g. ``self.foo()``).
    """
    index: dict[tuple[str, str], str] = {}
    for node in graph.iter_nodes():
        if node.kind in (NodeKind.FUNCTION, NodeKind.CLASS) and "." not in node.name:
            index[(node.file_path, node.name)] = node.id
    return index


def _build_import_name_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, local_name) -> target_node_id from IMPORTS edges.

    For 'from X import Y': local_name is Y (or alias if aliased).
    For 'import X.Y.Z as W': local_name is W.

    Function-local (``deferred``) imports apply file-wide as a fallback: a
    module-scope binding of the same name wins, and two deferred imports that bind
    one name to different targets are dropped as ambiguous.
    """
    index: dict[tuple[str, str], str] = {}
    deferred: dict[tuple[str, str], str | None] = {}
    for edge in graph.get_edges(edge_type=EdgeType.IMPORTS):
        # Extract importing file path from source_id
        # source_id format: "{file_path}:{filename}:File"
        source_parts = edge.source_id.rsplit(":", 2)
        if len(source_parts) < 3:
            continue
        file_path = source_parts[0]

        # Extract local name: alias takes precedence, else target name
        alias = edge.metadata.get("alias")
        if alias:
            local_name = alias
        else:
            # Target name from target_id: "{file_path}:{name}:{kind}"
            target_parts = edge.target_id.rsplit(":", 2)
            if len(target_parts) < 3:
                continue
            local_name = target_parts[1]
            if target_parts[2] == NodeKind.FILE:
                # A module import binds the module's name, not the file's node name.
                if edge.metadata.get("import_style") == "import":
                    import_path = edge.metadata.get("import_path") or ""
                    if "." in import_path:
                        continue  # ``import a.b`` binds ``a``, which is not this target
                    local_name = import_path
                else:  # ``from pkg import mod`` / ``from . import mod``
                    module_file = Path(target_parts[0])
                    local_name = module_file.parent.name if module_file.stem == "__init__" else module_file.stem
                if not local_name:
                    continue

        key = (file_path, local_name)
        if edge.metadata.get("deferred"):
            prev = deferred.get(key, edge.target_id)
            deferred[key] = edge.target_id if prev == edge.target_id else None
        else:
            index[key] = edge.target_id
    for key, target in deferred.items():
        if target is not None:
            index.setdefault(key, target)
    return index


def _build_module_import_names(graph: KnowledgeGraph) -> dict[str, frozenset[str]]:
    """file_path -> names bound at module scope by an import statement (internal or external)."""
    out: dict[str, frozenset[str]] = {}
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.metadata:
            continue
        names: set[str] = set()
        for rec in node.metadata.get("py_imports") or ():
            if rec.get("deferred") or rec.get("is_star"):
                continue
            pairs = rec.get("names") or []
            if not pairs:  # ``import a.b.c`` binds ``a``
                names.add(rec.get("module_path", "").split(".", 1)[0])
            for pair in pairs:
                names.add(pair[1] if len(pair) > 1 and pair[1] else pair[0])
        names.discard("")
        if names:
            out[node.file_path] = frozenset(names)
    return out


def _build_class_method_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (class_id, method_name) -> method_node_id from DEFINES edges."""
    index: dict[tuple[str, str], str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        target = graph.get_node(edge.target_id)
        if target and target.kind == NodeKind.METHOD:
            index[(edge.source_id, target.name)] = target.id
    return index


def _build_name_to_nodes_index(
    graph: KnowledgeGraph,
) -> dict[str, list[Node]]:
    """Build symbol_name -> [Node] for tier 4 global fuzzy matching.

    Tier 4 only resolves simple (bare-name) calls, which can never reach a
    method, so methods are not candidates.
    """
    index: dict[str, list[Node]] = {}
    for node in graph.iter_nodes():
        if node.kind in (NodeKind.FUNCTION, NodeKind.CLASS) and "." not in node.name:
            index.setdefault(node.name, []).append(node)
    return index


# ---------------------------------------------------------------------------
# Call extraction
# ---------------------------------------------------------------------------


def _extract_calls_from_file(
    file_path: str,
    graph: KnowledgeGraph,
    repo_path: Path,
    parser: Parser,
) -> list[RawCall]:
    """Extract all call expressions from function/method bodies in a file."""
    try:
        source = (repo_path / file_path).read_bytes()
    except OSError:
        return []

    tree = cached_parse(parser, source)
    if tree.root_node.has_error:
        return []

    calls: list[RawCall] = []
    file_node_id = f"{file_path}:{Path(file_path).name}:File"

    # Build a map of function/class nodes in this file for caller ID construction
    _extract_from_children(tree.root_node.children, calls, file_path, file_node_id, graph)

    file_defs = _unimported_file_defs(tree.root_node)
    if file_defs:
        for raw in calls:
            raw.file_defs = file_defs

    # Receiver types for calls made at module scope (e.g. ``__main__`` blocks)
    module_calls = [c for c in calls if c.caller_node_id == file_node_id and c.call_type == "attribute"]
    if module_calls:
        hints = _collect_receiver_hints(tree.root_node)
        for raw in module_calls:
            raw.receiver_hint = raw.receiver_hint or hints.get(raw.receiver or "")

    return calls


def _unimported_file_defs(root: Any) -> frozenset[str]:
    """Names of non-method ``def``/``class`` statements at any depth that the file never imports.

    The parser extracts only top-level and class-level definitions, so a def under a module-level
    ``if``/``try``, under ``__main__`` or nested in a function has no node. A bare call to such a
    name is that local def: it must not be name-matched to a same-named symbol elsewhere. A name
    the file also imports (e.g. ``try: from x import f`` / ``except ImportError: def f``) stays
    ambiguous, and methods never count, since a bare name cannot reach a method.
    """
    defs: set[str] = set()
    imported: set[str] = set()
    stack = [(root, False)]
    while stack:
        node, in_class_body = stack.pop()
        kind = node.type
        if kind in ("function_definition", "class_definition"):
            name = node.child_by_field_name("name")
            if name is not None and not in_class_body:
                defs.add(name.text.decode("utf-8", errors="replace"))
            body = node.child_by_field_name("body")
            for child in node.children:
                if kind == "class_definition" and body is not None and child.id == body.id:
                    stack.extend((stmt, True) for stmt in child.children)  # direct class-body statements
                else:
                    stack.append((child, False))
            continue
        if kind in ("import_statement", "import_from_statement"):
            for child in node.named_children:
                if child.type == "aliased_import":
                    alias = child.child_by_field_name("alias")
                    if alias is not None:
                        imported.add(alias.text.decode("utf-8", errors="replace"))
                elif child.type == "dotted_name" and child != node.child_by_field_name("module_name"):
                    imported.add(child.text.decode("utf-8", errors="replace").split(".")[0])
                elif child.type == "dotted_name" and kind == "import_statement":
                    imported.add(child.text.decode("utf-8", errors="replace").split(".")[0])
            continue
        # a def under a decorator, ``if`` or ``try`` in a class body is still a method
        for child in node.children:
            stack.append((child, in_class_body))
    return frozenset(defs - imported)


def _extract_from_children(
    children: list[Any],
    out: list[RawCall],
    file_path: str,
    file_node_id: str,
    graph: KnowledgeGraph,
    class_name: str | None = None,
    class_node_id: str | None = None,
) -> None:
    """Walk top-level children to find function/class definitions and extract calls."""
    for child in children:
        actual = child
        decorator_nodes: list[Any] = []

        if child.type == "decorated_definition":
            # Collect decorator nodes for later call extraction
            for dec_child in child.children:
                if dec_child.type == "decorator":
                    decorator_nodes.append(dec_child)
            definition = child.child_by_field_name("definition")
            if definition is None:
                continue
            actual = definition

        if actual.type == "function_definition":
            name_node = actual.child_by_field_name("name")
            if name_node is None:
                continue
            func_name = name_node.text.decode("utf-8", errors="replace")

            if class_name:
                caller_id = f"{file_path}:{class_name}.{func_name}:{NodeKind.METHOD}"
                enclosing_class_id = _existing(graph, class_node_id)
            else:
                caller_id = f"{file_path}:{func_name}:{NodeKind.FUNCTION}"
                enclosing_class_id = None
            if graph.get_node(caller_id) is None:
                # e.g. a def nested in a module-level ``if``/``try`` that the parser
                # does not extract: attribute its calls to the enclosing scope.
                caller_id = _existing(graph, class_node_id) or file_node_id

            # Extract calls from function body
            body = actual.child_by_field_name("body")
            if body:
                aliases = _collect_local_aliases(body)
                start = len(out)
                _walk_for_calls(body, out, caller_id, file_path, enclosing_class_id, aliases)
                if len(out) > start:
                    local_names, local_imports = _collect_local_bindings(actual)
                    hints = None
                    for raw in out[start:]:
                        raw.local_names, raw.local_imports = local_names, local_imports
                        if raw.call_type == "attribute" and raw.receiver not in (None, "self", "cls"):
                            if hints is None:
                                hints = _collect_receiver_hints(actual)
                            raw.receiver_hint = hints.get(raw.receiver)

            # Decorators run when the ``def`` executes: the enclosing class body or module calls them
            dec_owner = (_existing(graph, class_node_id) if class_name else None) or file_node_id
            for dec_node in decorator_nodes:
                _extract_decorator_calls(dec_node, out, dec_owner, file_path, None)

        elif actual.type == "class_definition":
            name_node = actual.child_by_field_name("name")
            if name_node is None:
                continue
            cls_name = name_node.text.decode("utf-8", errors="replace")
            full_cls_name = f"{class_name}.{cls_name}" if class_name else cls_name
            cls_node_id = f"{file_path}:{full_cls_name}:{NodeKind.CLASS}"

            # Class decorators run when the ``class`` statement executes: the enclosing scope calls them
            dec_owner = (_existing(graph, class_node_id) if class_name else None) or file_node_id
            for dec_node in decorator_nodes:
                _extract_decorator_calls(dec_node, out, dec_owner, file_path, None)

            # Recurse into class body for methods
            body = actual.child_by_field_name("body")
            if body:
                _extract_from_children(
                    body.children,
                    out,
                    file_path,
                    file_node_id,
                    graph,
                    class_name=full_cls_name,
                    class_node_id=cls_node_id,
                )

        else:
            # Module-level or class-body statement (assignments, ``if __name__ ==
            # "__main__":`` blocks, registrations, ...): calls here run at import or
            # class-creation time, so the File or Class node is the caller.
            _walk_scope_statement(
                child, out, file_path, file_node_id, graph, class_name, class_node_id,
            )


def _existing(graph: KnowledgeGraph, *node_ids: str | None) -> str | None:
    """The first of *node_ids* that is a node in the graph (callers must never dangle)."""
    for nid in node_ids:
        if nid is not None and graph.get_node(nid) is not None:
            return nid
    return None


def _walk_scope_statement(
    node: Any,
    out: list[RawCall],
    file_path: str,
    file_node_id: str,
    graph: KnowledgeGraph,
    class_name: str | None,
    class_node_id: str | None,
) -> None:
    """Find calls in a module/class-body statement; nested definitions are handled as definitions."""
    if node.type in ("function_definition", "class_definition", "decorated_definition"):
        _extract_from_children([node], out, file_path, file_node_id, graph, class_name, class_node_id)
        return
    if node.type == "call":
        owner_id = _existing(graph, class_node_id) if class_name else None
        raw = _parse_call_node(node, owner_id or file_node_id, file_path, None)
        if raw is not None:
            out.append(raw)
    for child in node.children:
        _walk_scope_statement(child, out, file_path, file_node_id, graph, class_name, class_node_id)


def _walk_for_calls(
    node: Any,
    out: list[RawCall],
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    aliases: dict[str, Any] | None = None,
) -> None:
    """Recursively walk AST to find call nodes in a function/method body.

    *aliases* maps a local name to the attribute node it was bound to
    (``get_style = console.get_style``); a bare call to that name is parsed as
    the aliased attribute call.
    """
    if node.type == "call":
        raw = None
        func = node.child_by_field_name("function")
        if aliases and func is not None and func.type == "identifier":
            name = func.text.decode("utf-8", errors="replace")
            target = aliases.get(name)
            if target is not None:
                raw = _parse_callee(
                    target, node.start_point[0] + 1, _count_call_args(node),
                    source_node_id, file_path, enclosing_class_id,
                )
                if raw is not None:
                    raw.via_alias = name
        if raw is None:
            raw = _parse_call_node(node, source_node_id, file_path, enclosing_class_id)
        if raw is not None:
            out.append(raw)
    for child in node.children:
        _walk_for_calls(child, out, source_node_id, file_path, enclosing_class_id, aliases)


_SCOPE_NODES = frozenset({"function_definition", "class_definition", "lambda"})
_COMPREHENSIONS = frozenset({"list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression"})
_TARGET_GROUPS = frozenset({
    "pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern",
    "parenthesized_expression", "as_pattern_target", "expression_list",
})


def _collect_receiver_hints(scope_node: Any) -> dict[str, tuple[str, str]]:
    """Known types of local names in a function (or module) scope, as unresolved text.

    Returns name -> (how, text), how being ``annotation`` (``x: T`` parameter or
    assignment), ``constructor`` (``x = T(...)``, ``with T(...) as x``) or
    ``call_attr`` (``x = A.b(...)``: a module-qualified constructor or a
    classmethod factory, decided at resolution). An unannotated name keeps a
    type only if every assignment to it agrees (``None`` assignments ignored).
    """
    declared: dict[str, tuple[str, str]] = {}
    seen: dict[str, set[tuple[str, str] | None]] = {}

    def text(n: Any) -> str:
        return n.text.decode("utf-8", errors="replace")

    def call_hint(value: Any | None) -> tuple[str, str] | None:
        if value is None or value.type != "call":
            return None
        fn = value.child_by_field_name("function")
        if fn is None:
            return None
        if fn.type == "identifier":
            return ("constructor", text(fn))
        if fn.type == "attribute":
            obj = fn.child_by_field_name("object")
            if obj is not None and obj.type == "identifier":
                return ("call_attr", text(fn))
        return None

    def note(name_node: Any | None, hint: tuple[str, str] | None) -> None:
        if name_node is not None and name_node.type == "identifier":
            seen.setdefault(text(name_node), set()).add(hint)

    def unknown_targets(n: Any | None) -> None:
        if n is None:
            return
        if n.type == "identifier":
            note(n, None)
        elif n.type in _TARGET_GROUPS:
            for c in n.named_children:
                unknown_targets(c)

    params = scope_node.child_by_field_name("parameters") if scope_node.type == "function_definition" else None
    if params is not None:
        for p in params.named_children:
            if p.type in ("typed_parameter", "typed_default_parameter"):
                name = p.child_by_field_name("name")
                if name is None:
                    name = next((c for c in p.named_children if c.type == "identifier"), None)
                ann = p.child_by_field_name("type")
                if name is not None and name.type == "identifier" and ann is not None:
                    declared[text(name)] = ("annotation", text(ann))

    def visit(node: Any) -> None:
        for child in node.children:
            t = child.type
            if t in _SCOPE_NODES or t in _COMPREHENSIONS:
                continue
            if t == "assignment":
                left = child.child_by_field_name("left")
                ann = child.child_by_field_name("type")
                right = child.child_by_field_name("right")
                if left is not None and left.type == "identifier":
                    if ann is not None:
                        declared[text(left)] = ("annotation", text(ann))
                    elif right is not None and right.type == "none":
                        pass
                    else:
                        note(left, call_hint(right))
                else:
                    unknown_targets(left)
            elif t in ("augmented_assignment", "for_statement"):
                unknown_targets(child.child_by_field_name("left"))
            elif t == "named_expression":
                note(child.child_by_field_name("name"), None)
            elif t == "as_pattern":
                alias = child.child_by_field_name("alias")
                target = alias.named_children[0] if alias is not None and alias.named_children else None
                value = child.named_children[0] if child.named_children else None
                if child.parent is not None and child.parent.type == "with_item":
                    note(target, call_hint(value))
                else:
                    unknown_targets(alias)
            visit(child)

    body = scope_node.child_by_field_name("body") if scope_node.type == "function_definition" else scope_node
    if body is not None:
        visit(body)
    hints = dict(declared)
    for name, found in seen.items():
        if name in hints or len(found) != 1:
            continue
        only = next(iter(found))
        if only is not None:
            hints[name] = only
    return hints


def _normalize_annotation(ann: str) -> str | None:
    """``Optional[T]``, ``T | None``, ``"T"``, ``Union[T, None]`` -> ``T``; ``T[X]`` -> ``T``; else None."""
    ann = ann.strip().strip("'\"").strip()
    for wrapper in ("Optional[", "typing.Optional[", "Union[", "typing.Union["):
        if ann.startswith(wrapper) and ann.endswith("]"):
            parts = [x.strip() for x in ann[len(wrapper):-1].split(",")]
            parts = [x for x in parts if x != "None"]
            if len(parts) != 1:
                return None
            ann = parts[0]
    if "|" in ann:
        parts = [x.strip() for x in ann.split("|") if x.strip() != "None"]
        if len(parts) != 1:
            return None
        ann = parts[0]
    ann = ann.strip("'\"").split("[", 1)[0].strip()
    if not ann or not all(part.isidentifier() for part in ann.split(".")):
        return None
    return ann


class _ClassResolver:
    """Resolve type text to class node ids and look methods up through base classes."""

    def __init__(
        self,
        graph: KnowledgeGraph,
        import_name_index: dict[tuple[str, str], str],
        same_file_index: dict[tuple[str, str], str],
        class_method_index: dict[tuple[str, str], str],
    ) -> None:
        self.graph = graph
        self.imports = import_name_index
        self.same_file = same_file_index
        self.methods = class_method_index
        self._method_cache: dict[tuple[str, str], str | None] = {}

    def class_ref(self, ann: str, file_path: str) -> str | None:
        name = _normalize_annotation(ann)
        if name is None:
            return None
        if "." in name:
            head, _, tail = name.rpartition(".")
            if "." in head:
                return None
            module_id = self.imports.get((file_path, head))
            if module_id is None or not module_id.endswith(f":{NodeKind.FILE}"):
                return None
            cid = f"{module_id.rsplit(':', 2)[0]}:{tail}:{NodeKind.CLASS}"
            return cid if self.graph.get_node(cid) is not None else None
        target = self.imports.get((file_path, name)) or self.same_file.get((file_path, name))
        if target is not None and target.endswith(f":{NodeKind.CLASS}"):
            return target
        return None

    def from_hint(self, hint: tuple[str, str], file_path: str) -> str | None:
        how, ann = hint
        if how in ("annotation", "constructor"):
            return self.class_ref(ann, file_path)
        # call_attr ``A.b(...)``: module-qualified constructor, or a classmethod factory on class A
        cid = self.class_ref(ann, file_path)
        if cid is not None:
            return cid
        head, _, attr = ann.rpartition(".")
        owner = self.class_ref(head, file_path)
        if owner is None:
            return None
        method = self.graph.get_node(self.lookup(owner, attr) or "")
        if method is not None and "@classmethod" in (method.decorators or []):
            return owner
        return None

    def lookup(self, class_id: str, method_name: str) -> str | None:
        """Method ``method_name`` on ``class_id`` or its bases (breadth-first, depth-bounded)."""
        key = (class_id, method_name)
        if key in self._method_cache:
            return self._method_cache[key]
        found = None
        order, seen = [class_id], {class_id}
        i = 0
        while i < len(order) and i < 32:
            cid = order[i]
            i += 1
            found = self.methods.get((cid, method_name))
            if found is not None:
                break
            node = self.graph.get_node(cid)
            bases = (node.metadata or {}).get("base_classes") if node is not None else None
            for base in bases or ():
                if "=" in base:  # metaclass=..., keyword arguments
                    continue
                bid = self.class_ref(base, cid.rsplit(":", 2)[0])
                if bid is not None and bid not in seen:
                    seen.add(bid)
                    order.append(bid)
        self._method_cache[key] = found
        return found


def _collect_local_bindings(func_node: Any) -> tuple[frozenset[str], frozenset[str]]:
    """Names a function binds in its own scope: (non-import bindings, import bindings).

    Python makes a name bound anywhere in a function body local to the whole body
    (unless declared ``global``/``nonlocal``), so a bare call to it can never mean a
    module-level symbol. Bindings: parameters, assignment/loop/``with``/``except``
    targets, walrus names, nested ``def``/``class``, and imports. Nested scopes
    and comprehensions are not entered.
    """
    names: set[str] = set()
    imports: set[str] = set()
    declared: set[str] = set()

    def text(n: Any) -> str:
        return n.text.decode("utf-8", errors="replace")

    def bind_target(n: Any | None) -> None:
        if n is None:
            return
        if n.type == "identifier":
            names.add(text(n))
        elif n.type in _TARGET_GROUPS:
            for c in n.named_children:
                bind_target(c)

    params = func_node.child_by_field_name("parameters")
    if params is not None:
        for p in params.named_children:
            if p.type == "identifier":
                names.add(text(p))
                continue
            ident = p.child_by_field_name("name")
            if ident is None:
                ident = next((c for c in p.named_children if c.type == "identifier"), None)
            if ident is not None and ident.type == "identifier":
                names.add(text(ident))

    def visit(node: Any) -> None:
        for child in node.children:
            t = child.type
            if t in ("function_definition", "class_definition"):
                name = child.child_by_field_name("name")
                if name is not None:
                    names.add(text(name))
                continue
            if t == "lambda" or t in _COMPREHENSIONS:
                continue
            if t in ("assignment", "augmented_assignment", "for_statement"):
                bind_target(child.child_by_field_name("left"))
            elif t == "as_pattern":
                bind_target(child.child_by_field_name("alias"))
            elif t == "named_expression":
                bind_target(child.child_by_field_name("name"))
            elif t in ("global_statement", "nonlocal_statement"):
                declared.update(text(c) for c in child.named_children if c.type == "identifier")
            elif t in ("import_statement", "import_from_statement"):
                for n in child.children_by_field_name("name"):
                    if n.type == "aliased_import":
                        alias = n.child_by_field_name("alias")
                        if alias is not None:
                            imports.add(text(alias))
                    elif t == "import_statement":
                        imports.add(text(n).split(".", 1)[0])
                    else:
                        imports.add(text(n))
                continue
            visit(child)

    body = func_node.child_by_field_name("body")
    if body is not None:
        visit(body)
    return frozenset(names - declared), frozenset(imports - declared)


def _collect_local_aliases(body: Any) -> dict[str, Any]:
    """Find ``name = <identifier>.<attr>`` (or ``self.<attr>.<attr>``) bindings in a function body.

    Only unambiguous aliases are kept: a name assigned exactly once in the body
    (not counting nested functions/classes), to a plain attribute (not a call).
    """
    candidates: dict[str, Any] = {}
    assigned: dict[str, int] = {}

    def visit(node: Any) -> None:
        for child in node.children:
            if child.type in _SCOPE_NODES:
                continue
            if child.type in ("assignment", "augmented_assignment"):
                left = child.child_by_field_name("left")
                right = child.child_by_field_name("right")
                if left is not None and left.type == "identifier":
                    name = left.text.decode("utf-8", errors="replace")
                    assigned[name] = assigned.get(name, 0) + 1
                    if child.type == "assignment" and right is not None and right.type == "attribute":
                        obj = right.child_by_field_name("object")
                        if obj is not None and (obj.type == "identifier" or (
                            obj.type == "attribute"
                            and (inner := obj.child_by_field_name("object")) is not None
                            and inner.type == "identifier"
                            and inner.text == b"self"
                        )):
                            candidates[name] = right
            elif child.type in ("for_statement", "with_item", "named_expression"):
                target = child.child_by_field_name("left") or child.child_by_field_name("name")
                if target is not None and target.type == "identifier":
                    tname = target.text.decode("utf-8", errors="replace")
                    assigned[tname] = assigned.get(tname, 0) + 2  # rebinding: never an alias
            visit(child)

    visit(body)
    return {name: node for name, node in candidates.items() if assigned.get(name) == 1}


def _extract_decorator_calls(
    decorator_node: Any,
    out: list[RawCall],
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> None:
    """Extract the calls a decorator makes, attributed to *source_node_id* (the owner scope).

    - ``@decorator`` / ``@module.decorator``: the decorator itself is called with the function.
    - ``@decorator(...)`` / ``@obj.attr(...)``: the factory call, plus any calls in its arguments
      (the returned decorator is then called, but it has no name of its own).
    """
    for child in decorator_node.children:
        if child.type == "call":
            _walk_for_calls(child, out, source_node_id, file_path, enclosing_class_id)
        elif child.type in ("identifier", "attribute"):
            raw = _parse_callee(child, child.start_point[0] + 1, 1, source_node_id, file_path, enclosing_class_id)
            if raw is not None:
                out.append(raw)


def _count_call_args(call_node: Any) -> int:
    """Count arguments in a call expression from tree-sitter AST."""
    args_node = call_node.child_by_field_name("arguments")
    if args_node is None:
        return 0
    return len(args_node.named_children)


def _build_edge_metadata(call: RawCall, resolution_tier: str) -> dict[str, Any]:
    """Build standard metadata dict for a CALLS edge.

    Centralizes metadata construction so all resolution tiers produce
    consistent fields: call_line, resolution_tier, call_type, arg_count,
    is_method, source_line.
    """
    meta: dict[str, Any] = {
        "call_line": call.call_line,
        "resolution_tier": resolution_tier,
        "call_type": call.call_type,
        "arg_count": call.arg_count,
        "is_method": call.call_type != "simple",
        "source_line": call.call_line,
    }
    if call.via_alias:
        meta["via_alias"] = call.via_alias
    if call.caller_node_id.endswith(f":{NodeKind.FILE}"):
        meta["caller_scope"] = "module"
    elif call.caller_node_id.endswith(f":{NodeKind.CLASS}"):
        meta["caller_scope"] = "class_body"
    return meta


def _parse_call_node(
    call_node: Any,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> RawCall | None:
    """Parse a tree-sitter call node into a RawCall."""
    func_node = call_node.child_by_field_name("function")
    if func_node is None:
        return None
    return _parse_callee(
        func_node, call_node.start_point[0] + 1, _count_call_args(call_node),
        source_node_id, file_path, enclosing_class_id,
    )


def _parse_callee(
    func_node: Any,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> RawCall | None:
    """Build a RawCall from the callee expression of a call (identifier or attribute)."""
    if func_node.type == "identifier":
        # Simple call: foo()
        name = func_node.text.decode("utf-8", errors="replace")
        return RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=name,
            call_line=call_line,
            call_type="simple",
            arg_count=arg_count,
            receiver=None,
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
        )

    if func_node.type == "attribute":
        obj = func_node.child_by_field_name("object")
        attr = func_node.child_by_field_name("attribute")
        if not obj or not attr:
            return None

        method_name = attr.text.decode("utf-8", errors="replace")

        # Check for chained call: foo().bar() -- skip outer, inner found by recursion
        if obj.type == "call":
            return None

        # self.method()
        if obj.type == "identifier" and obj.text.decode("utf-8", errors="replace") == "self":
            return RawCall(
                caller_node_id=source_node_id,
                caller_file=file_path,
                call_name=method_name,
                call_line=call_line,
                call_type="self_method",
                arg_count=arg_count,
                receiver="self",
                attr_chain=None,
                enclosing_class_id=enclosing_class_id,
            )

        # self.client.method()
        if obj.type == "attribute":
            inner_obj = obj.child_by_field_name("object")
            inner_attr = obj.child_by_field_name("attribute")
            if inner_obj and inner_obj.type == "identifier" and inner_obj.text.decode("utf-8", errors="replace") == "self" and inner_attr:
                attr_name = inner_attr.text.decode("utf-8", errors="replace")
                return RawCall(
                    caller_node_id=source_node_id,
                    caller_file=file_path,
                    call_name=method_name,
                    call_line=call_line,
                    call_type="self_attr_method",
                    arg_count=arg_count,
                    receiver="self",
                    attr_chain=[attr_name, method_name],
                    enclosing_class_id=enclosing_class_id,
                )

        # obj.method() -- generic attribute call
        if obj.type == "identifier":
            receiver_name = obj.text.decode("utf-8", errors="replace")
            return RawCall(
                caller_node_id=source_node_id,
                caller_file=file_path,
                call_name=method_name,
                call_line=call_line,
                call_type="attribute",
                arg_count=arg_count,
                receiver=receiver_name,
                attr_chain=None,
                enclosing_class_id=enclosing_class_id,
            )

    return None


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _resolve_call(
    call: RawCall,
    same_file_index: dict[tuple[str, str], str],
    import_name_index: dict[tuple[str, str], str],
    class_method_index: dict[tuple[str, str], str],
    name_to_nodes: dict[str, list[Node]],
    graph: KnowledgeGraph,
    stats: _ResolutionStats,
    module_import_names: dict[str, frozenset[str]] | None = None,
    classes: _ClassResolver | None = None,
) -> Edge | None:
    """Resolve a single call through the 4-tier cascade. First match wins."""
    stats.total += 1
    simple = call.call_type == "simple"
    # A bare name bound in the caller's own scope is that local binding, never a
    # module-level symbol; one bound by a local import is resolved only via imports.
    local = simple and call.call_name in call.local_names
    local_import = simple and call.call_name in call.local_imports

    # A simple call to the enclosing function's own name is recursion: it binds
    # to the caller itself. Stop here, so it never falls through to the fuzzy
    # tier (which would link an unrelated same-named function elsewhere).
    if call.call_type == "simple" and same_file_index.get((call.caller_file, call.call_name)) == call.caller_node_id:
        stats.resolved += 1
        stats.self_calls += 1
        return None

    if local:
        stats.scope_bound += 1
        stats.skipped += 1
        return None

    # Tier 1: Same-file (confidence 1.0) -- simple calls only
    edge = None if local_import else _resolve_tier1(call, same_file_index)
    if edge is not None:
        stats.resolved += 1
        stats.same_file += 1
        return edge

    # Tier 2: Import-resolved (confidence 1.0)
    # ``x.m()`` where x is bound in the caller's scope is not the imported x
    receiver_local = call.call_type == "attribute" and call.receiver in call.local_names
    edge = None if receiver_local else _resolve_tier2(call, import_name_index, class_method_index, same_file_index)
    if edge is not None:
        stats.resolved += 1
        stats.import_resolved += 1
        return edge

    # Tier 3: Receiver method (confidence 0.8)
    edge = _resolve_tier3(call, class_method_index, import_name_index, same_file_index, graph, classes)
    if edge is not None:
        stats.resolved += 1
        stats.receiver_method += 1
        return edge

    # Tier 4: Global fuzzy (confidence 0.5) -- simple calls only. A bare name the
    # file or function imports, that tiers 1-2 did not resolve, comes from outside
    # the repo: never match it by name.
    if simple and (local_import or call.call_name in (module_import_names or {}).get(call.caller_file, ())):
        stats.scope_bound += 1
        stats.skipped += 1
        return None
    # ... nor a name the calling file defines itself in a scope the parser does not extract
    if simple and call.call_name in call.file_defs:
        stats.scope_bound += 1
        stats.skipped += 1
        return None
    edge = _resolve_tier4(call, name_to_nodes)
    if edge is not None:
        stats.resolved += 1
        stats.global_fuzzy += 1
        return edge

    stats.skipped += 1
    logger.debug(
        "Unresolved call: %s (type=%s) in %s at line %d",
        call.call_name,
        call.call_type,
        call.caller_file,
        call.call_line,
    )
    return None


def _resolve_tier1(
    call: RawCall,
    same_file_index: dict[tuple[str, str], str],
) -> Edge | None:
    """Tier 1: Same-file resolution (confidence 1.0). Simple calls only."""
    if call.call_type != "simple":
        return None
    target_id = same_file_index.get((call.caller_file, call.call_name))
    if target_id is None:
        return None
    # Don't create self-referential edges
    if target_id == call.caller_node_id:
        return None
    return Edge(
        source_id=call.caller_node_id,
        target_id=target_id,
        type=EdgeType.CALLS,
        confidence=1.0,
        metadata=_build_edge_metadata(call, "same_file"),
    )


def _resolve_tier2(
    call: RawCall,
    import_name_index: dict[tuple[str, str], str],
    class_method_index: dict[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str] | None = None,
) -> Edge | None:
    """Tier 2: Import-resolved (confidence 1.0)."""
    if call.call_type == "simple":
        target_id = import_name_index.get((call.caller_file, call.call_name))
        if target_id is not None:
            return Edge(
                source_id=call.caller_node_id,
                target_id=target_id,
                type=EdgeType.CALLS,
                confidence=1.0,
                metadata=_build_edge_metadata(call, "import_resolved"),
            )

    # For attribute calls: receiver.method() where receiver is an imported name
    if call.call_type == "attribute" and call.receiver:
        target_id = import_name_index.get((call.caller_file, call.receiver))
        if target_id is not None:
            # The import resolves to a class -- look up the method on it -- or to a
            # module: a name it defines at top level, else one it imports (re-export).
            method_id = class_method_index.get((target_id, call.call_name))
            if method_id is None and target_id.endswith(f":{NodeKind.FILE}") and same_file_index is not None:
                module_file = target_id.rsplit(":", 2)[0]
                method_id = same_file_index.get((module_file, call.call_name)) or import_name_index.get(
                    (module_file, call.call_name)
                )
                if method_id is not None and method_id.endswith(f":{NodeKind.FILE}"):
                    method_id = None  # a submodule, not a callable
            if method_id is not None:
                return Edge(
                    source_id=call.caller_node_id,
                    target_id=method_id,
                    type=EdgeType.CALLS,
                    confidence=1.0,
                    metadata=_build_edge_metadata(call, "import_resolved"),
                )

    return None


def _resolve_tier3(
    call: RawCall,
    class_method_index: dict[tuple[str, str], str],
    import_name_index: dict[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
    graph: KnowledgeGraph,
    classes: _ClassResolver | None = None,
) -> Edge | None:
    """Tier 3: Receiver method resolution (confidence 0.8)."""
    if classes is None:
        classes = _ClassResolver(graph, import_name_index, same_file_index, class_method_index)

    # self.method() / cls.method() -- the enclosing class or its bases
    is_cls = call.call_type == "attribute" and call.receiver == "cls" and call.receiver_hint is None
    if (call.call_type == "self_method" or is_cls) and call.enclosing_class_id:
        method_id = classes.lookup(call.enclosing_class_id, call.call_name)
        if method_id is not None:
            return Edge(
                source_id=call.caller_node_id,
                target_id=method_id,
                type=EdgeType.CALLS,
                confidence=0.8,
                metadata=_build_edge_metadata(call, "receiver_method"),
            )

    # self.client.method() -- resolve self.client's type, then look up method
    if call.call_type == "self_attr_method" and call.enclosing_class_id and call.attr_chain:
        attr_name = call.attr_chain[0]  # "client"
        method_name = call.attr_chain[1]  # "method"

        resolved_class_id = _resolve_self_attr_type(
            call.enclosing_class_id,
            attr_name,
            class_method_index,
            import_name_index,
            same_file_index,
            graph,
        )
        if resolved_class_id is not None:
            method_id = classes.lookup(resolved_class_id, method_name)
            if method_id is not None:
                return Edge(
                    source_id=call.caller_node_id,
                    target_id=method_id,
                    type=EdgeType.CALLS,
                    confidence=0.8,
                    metadata=_build_edge_metadata(call, "receiver_method"),
                )

    # x.method() where the local x has a known type (annotation, constructor, factory)
    if call.call_type == "attribute" and call.receiver_hint is not None:
        class_id = classes.from_hint(call.receiver_hint, call.caller_file)
        if class_id is not None:
            method_id = classes.lookup(class_id, call.call_name)
            if method_id is not None:
                return Edge(
                    source_id=call.caller_node_id,
                    target_id=method_id,
                    type=EdgeType.CALLS,
                    confidence=0.8,
                    metadata=_build_edge_metadata(call, "receiver_method"),
                )

    return None


def _resolve_self_attr_type(
    class_node_id: str,
    attr_name: str,
    class_method_index: dict[tuple[str, str], str],
    import_name_index: dict[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
    graph: KnowledgeGraph,
) -> str | None:
    """Resolve self.attr to the class node ID of the attribute's type.

    Strategy:
    1. Find __init__ method on the class
    2. Parse __init__ parameters for type annotations (e.g., client: SomeClient)
    3. Check class-level type annotations in the class body
    4. Resolve the type name to a class node via import/same-file index
    """
    # Extract file_path from class_node_id
    parts = class_node_id.rsplit(":", 2)
    if len(parts) < 3:
        return None
    file_path = parts[0]

    # Step 1: Look for __init__ and parse parameter types
    init_id = class_method_index.get((class_node_id, "__init__"))
    if init_id:
        init_node = graph.get_node(init_id)
        if init_node and init_node.parameters:
            type_name = _extract_param_type(init_node.parameters, attr_name)
            if type_name:
                resolved = _resolve_type_name(type_name, file_path, import_name_index, same_file_index)
                if resolved:
                    return resolved

    # Step 2: Check class body for type annotations
    class_node = graph.get_node(class_node_id)
    if class_node and class_node.metadata:
        fields = class_node.metadata.get("fields")
        if isinstance(fields, dict) and attr_name in fields:
            type_name = fields[attr_name]
            resolved = _resolve_type_name(type_name, file_path, import_name_index, same_file_index)
            if resolved:
                return resolved

    logger.debug("Could not resolve self.%s type in class %s", attr_name, class_node_id)
    return None


def _extract_param_type(parameters: str, param_name: str) -> str | None:
    """Extract type annotation for a parameter from a parameter string.

    Parameters string example: "(self, client: SomeClient, timeout: int = 30)"
    """
    for match in _PARAM_TYPE_RE.finditer(parameters):
        if match.group(1) == param_name:
            return match.group(2)
    return None


def _resolve_type_name(
    type_name: str,
    file_path: str,
    import_name_index: dict[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
) -> str | None:
    """Resolve a type name to a class node ID."""
    # Check import index first (most common case)
    target_id = import_name_index.get((file_path, type_name))
    if target_id is not None:
        return target_id

    # Check same-file index
    target_id = same_file_index.get((file_path, type_name))
    if target_id is not None:
        return target_id

    return None


def _resolve_tier4(
    call: RawCall,
    name_to_nodes: dict[str, list[Node]],
) -> Edge | None:
    """Tier 4: Global fuzzy match (confidence 0.5). Simple calls only."""
    if call.call_type != "simple":
        return None

    # Blocklist check -- only applies to tier 4
    if call.call_name in BUILTIN_BLOCKLIST:
        return None

    candidates = name_to_nodes.get(call.call_name)
    if not candidates:
        return None

    # Filter out self-references
    candidates = [c for c in candidates if c.id != call.caller_node_id]
    if not candidates:
        return None

    if len(candidates) == 1:
        return Edge(
            source_id=call.caller_node_id,
            target_id=candidates[0].id,
            type=EdgeType.CALLS,
            confidence=0.5,
            metadata=_build_edge_metadata(call, "global_fuzzy"),
        )

    # Multiple candidates: pick closest by directory distance
    scored = sorted(candidates, key=lambda c: _directory_distance(call.caller_file, c.file_path))

    # If the top two have the same distance, it's ambiguous -- skip
    if len(scored) >= 2 and _directory_distance(call.caller_file, scored[0].file_path) == _directory_distance(call.caller_file, scored[1].file_path):
        logger.debug(
            "Ambiguous global fuzzy match for '%s' in %s -- skipping",
            call.call_name,
            call.caller_file,
        )
        return None

    return Edge(
        source_id=call.caller_node_id,
        target_id=scored[0].id,
        type=EdgeType.CALLS,
        confidence=0.5,
        metadata=_build_edge_metadata(call, "global_fuzzy"),
    )


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def _directory_distance(file_a: str, file_b: str) -> int:
    """Count non-shared path components between two file paths.

    Lower = closer. Same directory = 0.
    """
    parts_a = Path(file_a).parent.parts
    parts_b = Path(file_b).parent.parts
    shared = 0
    for a, b in zip(parts_a, parts_b):
        if a == b:
            shared += 1
        else:
            break
    return (len(parts_a) - shared) + (len(parts_b) - shared)
