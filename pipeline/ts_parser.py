"""Parse TypeScript/TSX files via tree-sitter, extract symbol nodes, build SymbolTable.

Pipeline stage: takes a KnowledgeGraph with frontend/-prefixed File nodes,
returns it enriched with Function/Class/Method/Interface/TypeAlias/Constant/Enum/
Component/Hook nodes and DEFINES/CALLS edges.
"""

from __future__ import annotations

import functools
import heapq
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from tree_sitter import Language, Parser, Query, Tree
from tree_sitter import Node as SyntaxNode
from tree_sitter_typescript import language_tsx, language_typescript

from code_intel.constants import MEMBER_INSTALLATIONS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import ts_fields, ts_recover, ts_shown
from pipeline.frameworks.tsast import walk
from pipeline.languages.of_file import LANGUAGE, as_text_says, suffix
from pipeline.parse_cache import typescript_files
from pipeline.references import NAMED, declares, is_script, names_read, places_of, shared_lines
from pipeline.source import Places, read_source
from pipeline.symbol_names import DefinitionIds, by_turn
from pipeline.symbol_table import SymbolTable
from pipeline.syntax_search import captures
from pipeline.ts_components import COMPONENT_EXTENSIONS, Code, code_of
from pipeline.ts_fields import fields_of
from pipeline.ts_file_walker import TS_ONLY_EXTENSIONS, is_ts_test_path
from pipeline.ts_files import frontend_files, note_prefix, ts_mount
from pipeline.ts_flow import Flow, Held, Marks
from pipeline.ts_recover import modules_in_types, parse_ts
from pipeline.ts_scopes import (
    FUNCTIONS,
    array_binding_value,
    binder,
    block_function_binding,
    execution_scope,
    in_one_case_only,
    is_rebound,
    member_key,
    names_bound_by,
    parameters,
    pattern_names,
)
from pipeline.workspace_graph import FRONTEND

# The TypeScript grammar is used only for TS files without JSX; .tsx and every JavaScript file (which may hold
# JSX) use the TSX grammar, which parses plain JavaScript as well.
_TS_GRAMMAR_EXTENSIONS = frozenset({".ts", ".mts", ".cts"})

TSX_LANGUAGE = Language(language_tsx())
TS_LANGUAGE = Language(language_typescript())


def language_of(ending: str) -> Language:
    """The grammar that reads a file with this ending: that of TypeScript with JSX for all but those in which ``<T>x`` is a type."""
    return TS_LANGUAGE if ending in _TS_GRAMMAR_EXTENSIONS else TSX_LANGUAGE


class Parsed(NamedTuple):
    source: bytes  # what the tree is of: the file, or the code of a component file
    tree: Tree
    typed: bool  # TypeScript, not JavaScript
    code: Code | None  # of a component file


@functools.cache
def _parser(language: Language) -> Parser:
    return Parser(language)


def parse_file(path: str, source: bytes) -> Parsed:
    """A TypeScript or JavaScript file, or the code of a component file, by the grammar that it is written in."""
    code = code_of(path, source)
    ending = suffix(as_text_says(path, source))
    plain = ending in _TS_GRAMMAR_EXTENSIONS if code is None else code.language == "ts"
    typed = ending in TS_ONLY_EXTENSIONS if code is None else code.language != "js"
    text = source if code is None else code.source
    return Parsed(text, parse_ts(_parser(TS_LANGUAGE if plain else TSX_LANGUAGE), text), typed, code)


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
        "variable_declaration",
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
_FIELDS = frozenset({"public_field_definition", "field_definition"})
_VALUE_HOLDERS = frozenset({"variable_declarator", "public_field_definition", "pair"})  # may hold a function
_NAMED_HOLDERS = _CLASS_TYPES | _VALUE_HOLDERS | {"function_declaration", "generator_function_declaration", "method_definition"}
_FUNCTION_NODES = _FUNCTION_VALUES | {"function_declaration", "generator_function_declaration", "method_definition"}
_TEXTS = frozenset({"string", "template_string"})
_LONGEST_TEXT = 60  # of what a call says beside the function that it gets, in that function's name
_DEFINITION_KINDS = frozenset({NodeKind.FUNCTION, NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.CLASS, NodeKind.METHOD})
_FUNC_BOUNDARY_TYPES = frozenset({"arrow_function", "function_declaration", "function_expression", "function"})

# Hook name regex: use followed by uppercase letter (e.g. useAuth, useState)
_HOOK_NAME_RE = re.compile(r"^use[A-Z]")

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


def is_hook_name(name: str) -> bool:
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
        if name in ts_shown.WRAPPERS:
            return name

    elif callee_node.type == "member_expression":
        prop_node = callee_node.child_by_field_name("property")
        if prop_node:
            name = prop_node.text.decode("utf-8", errors="replace")
            if name in ts_shown.WRAPPERS:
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


class DefinitionValue(NamedTuple):
    expression: SyntaxNode
    definition: SyntaxNode | None
    wrapper: str | None


def function_or_class_value(value: SyntaxNode | None) -> DefinitionValue | None:
    """The definition this expression supplies directly or through a recognized wrapper."""
    value = unwrap_expression(value)
    if value is None:
        return None
    if value.type in _FUNCTION_VALUES or value.type == "class":
        return DefinitionValue(value, value, None)
    if value.type == "call_expression" and (wrapper := _get_wrapper_name(value.child_by_field_name("function"))):
        return DefinitionValue(value, _find_inner_function(value.child_by_field_name("arguments")), wrapper)
    return None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def parse_ts_repo(
    graph: KnowledgeGraph,
    frontend_root: Path,
    changed_files: set[str] | None = None,
    *,
    with_file_uses: bool = True,
) -> tuple[KnowledgeGraph, SymbolTable]:
    """Parse all TypeScript files in the graph and extract symbol nodes.

    Iterates over File nodes with frontend/ prefix in the graph (created by
    walk_ts_repo), parses each .ts/.tsx file via tree-sitter-typescript,
    extracts symbols, adds nodes + DEFINES edges, and builds a SymbolTable.

    Uses two grammars: TSX for .tsx files, TypeScript for .ts files; a component file has that of its script.

    Args:
        graph: KnowledgeGraph pre-populated with frontend/ File/Folder nodes.
        frontend_root: Absolute path to the Frontend repository root.
        changed_files: When provided, only parse files in this set (incremental mode).
            When None, parse all files (full build, backward compatible).
        with_file_uses: Include the file surface and reads of names for graph consumers.

    Returns:
        Tuple of (enriched KnowledgeGraph, SymbolTable).
    """
    symbol_table = SymbolTable()
    prefix = note_prefix(graph)

    for node in frontend_files(graph, changed_files):
        file_path = node.file_path
        real_path = frontend_root / file_path.removeprefix(ts_mount(graph))

        # Read file bytes
        try:
            source = read_source(real_path)
        except OSError:
            continue

        parsed = parse_file(file_path, source)
        source, tree = parsed.source, parsed.tree
        found, shown, fields, marks = file_captures(tree, parsed.typed, with_file_uses=with_file_uses)
        _update_file_metadata(node, tree, source, found, shown if with_file_uses else None, component=parsed.code is not None)
        symbol_nodes, defines_edges = _extract_ts_symbols(tree, source, file_path, found, typed=parsed.typed)
        _of_a_program(file_path, symbol_nodes)
        if parsed.code is not None:  # to whoever imports the file it is its component
            node.metadata = {**(node.metadata or {}), GIVES_DEFAULT: True}
        facts: dict[str, object] = {
            "shared_lines": shared_lines(tree.root_node),
            "script": parsed.code is None and is_script(tree.root_node),
            NO_COMMONJS_RECEIVER: (
                not commonjs_receiver_source(source, parsed.typed)
                or parsed.code is not None
                or any(child.type == "export_statement" for child in tree.root_node.children)
            ),
        }
        if with_file_uses:
            own: dict[str, bool] = {}
            for sym_node in symbol_nodes:
                own[sym_node.name] = own.get(sym_node.name, False) or sym_node.id != f"{file_path}:{sym_node.name}:{sym_node.kind}"
            kinds: dict[str, set[str]] = defaultdict(set)
            for sym_node in symbol_nodes:
                kinds[sym_node.name].add(sym_node.kind)
            reads, idle = names_read(tree, source, own, found, kinds)
            facts = {"name_reads": reads, IDLE_LINES: idle, **facts}
        kept = {key: held for key, held in (node.metadata or {}).items() if key not in facts}
        node.metadata = {**kept, **{key: held for key, held in facts.items() if held or key == "name_reads"}}
        for field in _of_a_program(file_path, fields_of(tree, source, file_path, symbol_nodes, typed=parsed.typed, groups=fields)):
            graph.add_node(field)
        if parsed.code is not None:
            component = _component(file_path, parsed.code)
            symbol_nodes.append(component)
            defines_edges.append(Edge(source_id=node.id, target_id=component.id, type=EdgeType.DEFINES))

        for sym_node in symbol_nodes:
            if prefix and sym_node.metadata and MEMBER_BODY in sym_node.metadata:
                sym_node.metadata[MEMBER_BODY] = prefix + sym_node.metadata[MEMBER_BODY]
            if node.is_test:  # a test file's definitions are tests: dead code keeps them, impact lists them apart
                sym_node.is_test = True
            graph.add_node(sym_node)
            symbol_table.add(sym_node)
        for edge in defines_edges:
            graph.add_edge(edge)
        if (files := typescript_files()) is not None:
            files[file_path] = parsed, marks
        del found, shown, fields, marks

    return graph, symbol_table


_Found = Mapping[str, list[SyntaxNode]]  # capture name -> nodes in source order


def found_in(tree: Tree, *, member_writes: bool = False, typed: bool = False) -> _Found:
    """The definitions inside functions and objects, the loads of modules and the names of members, all in one walk through a file."""
    return captures(_file_query(tree.language, member_writes, typed), tree.root_node)


@functools.cache
def _file_query(language: Language, member_writes: bool, typed: bool) -> Query:
    return Query(language, _file_patterns(member_writes, typed))


def _file_patterns(member_writes: bool, typed: bool) -> str:
    writes = (_OBJECT_WRITES if typed else _MEMBER_WRITES) if member_writes else ""
    return " ".join((_NESTED, writes, _LOADS, *NAMED))


@functools.cache
def _combined_query(language: Language, typed: bool, with_file_uses: bool = True) -> Query:
    """Keep capture names separate, including references to them in predicates."""
    surface = ts_shown.patterns() if with_file_uses else ""
    patterns = (_file_patterns(True, typed), surface, ts_fields.PATTERNS, ts_recover.marked_patterns())
    return Query(language, "\n".join(pattern.replace("@", f"@p{i}.") for i, pattern in enumerate(patterns)))


def file_captures(tree: Tree, typed: bool, *, with_file_uses: bool = True) -> list[dict[str, list[SyntaxNode]]]:
    """Search one parse once. Only the call tracer's part goes on to the next phase."""
    parts: list[dict[str, list[SyntaxNode]]] = [{}, {}, {}, {}]
    for name, nodes in captures(_combined_query(tree.language, typed, with_file_uses), tree.root_node).items():
        reader, _, capture = name.partition(".")
        parts[int(reader[1:])][capture] = nodes
    return parts


def _component(file_path: str, code: Code) -> Node:
    """The component that a Vue or Svelte file is, by the name of the file. All of the file is its code."""
    name = PurePosixPath(file_path).stem
    return Node(
        id=f"{file_path}:{name}:{NodeKind.COMPONENT}", kind=NodeKind.COMPONENT, name=name, file_path=file_path,
        start_line=1, end_line=max(1, len(code.file.splitlines())),
        metadata={"exported": True, "default_export": True, "repo": "fe", "whole_file": True},
    )  # fmt: skip


def read_symbols(file_path: str, source: bytes) -> tuple[Parsed, list[Node]]:
    """A file as a build reads it, and its symbols, without a graph."""
    parsed = parse_file(file_path, source)
    symbols = _extract_ts_symbols(
        parsed.tree, parsed.source, file_path, found_in(parsed.tree, member_writes=True, typed=parsed.typed), typed=parsed.typed
    )[0]
    return parsed, symbols if parsed.code is None else [*symbols, _component(file_path, parsed.code)]


def _of_a_program(file_path: str, symbols: Iterable[Node]) -> list[Node]:
    """The symbols of a file, which hold its language where it has no ending that says it."""
    found = list(symbols)
    for symbol in found if not suffix(file_path) else ():
        symbol.metadata = {**(symbol.metadata or {}), LANGUAGE: "typescript"}
    return found


def _update_file_metadata(node: Node, tree: Tree, source: bytes, found: _Found, shown: dict[str, list[SyntaxNode]] | None, *, component: bool) -> None:
    # Valid declarations around a syntax error remain useful. Keep them and
    # expose the partial parse to callers that check the file's completeness.
    if tree.root_node.has_error:
        node.metadata = {**(node.metadata or {}), "parse_error": True}
    if any(_default_of(child) is not None for child in tree.root_node.children):
        node.metadata = {**(node.metadata or {}), GIVES_DEFAULT: True}
    if shown is not None:
        node.metadata = {**(node.metadata or {}), "shown": ts_shown.digest(tree, source, component=component, groups=shown)}
    imports = _extract_imports(tree, source, found)
    if imports:
        node.metadata = {**(node.metadata or {}), "imports": imports}


#: On a File that has a default export
GIVES_DEFAULT = "gives_default"
#: A parsed file that cannot supply a CommonJS receiver body.
NO_COMMONJS_RECEIVER = "no_commonjs_receiver"
#: On a File: name of a definition -> the lines where it stands and uses nothing (`names_read`)
IDLE_LINES = "idle_lines"
#: On the default export of a file that is exported by its name as well: ``export function Card() {}`` and ``export default Card``
NAMED_TOO = "named_too"
ASSIGNED_FUNCTION_AT = "assigned_function_at"
MEMBER_BODY = "member_body"
MUTABLE_FUNCTION_AT = "mutable_function_at"
MUTABLE_FUNCTION_PARAMETERS = "mutable_function_parameters"
LATE_VALUE_EXPORT = "late_value_export"


def commonjs_receiver_source(source: bytes, typed: bool) -> bool:
    """Whether the text might contain a receiver body installed in CommonJS exports."""
    return not typed and b"exports" in source and b"this" in source


def member_body(node: Node) -> str | None:
    """The supplying function is in the same file. Its stored id keeps the TS mount even at real paths."""
    body = (node.metadata or {}).get(MEMBER_BODY)
    if body is not None and body.startswith(f"{FRONTEND}/{node.file_path}:"):
        return body.removeprefix(f"{FRONTEND}/")
    return body


def require_alias(statement: SyntaxNode) -> tuple[SyntaxNode, SyntaxNode] | None:
    """Local name and source of a TypeScript ``import Name = require("...")``."""
    if any(node.type == "type" for node in statement.children):
        return None
    clause = next((node for node in statement.named_children if node.type == "import_require_clause"), None)
    if clause is None:
        return None
    name = next((node for node in clause.named_children if node.type == "identifier"), None)
    source = clause.child_by_field_name("source")
    return (name, source) if name is not None and source is not None else None


def assignment_spine(value: SyntaxNode | None) -> tuple[list[SyntaxNode], SyntaxNode | None]:
    """Assignments along the right-hand side share a lexical scope and a final value."""
    sites = []
    while value is not None and value.type == "assignment_expression":
        sites.append(value)
        value = unwrap_expression(value.child_by_field_name("right"))
    return sites, value


def _assignment_chain(value: SyntaxNode | None) -> tuple[list[SyntaxNode], SyntaxNode | None]:
    """Targets and final value of a chained assignment."""
    sites, terminal = assignment_spine(value)
    return [target for site in sites if (target := site.child_by_field_name("left")) is not None], terminal


def _commonjs_writes(statement: SyntaxNode) -> Iterator[tuple[list[SyntaxNode], SyntaxNode]]:
    """Writes in statements and initializers such as ``const app = exports = module.exports = {}``."""
    if statement.type == "expression_statement":
        targets, value = _assignment_chain(statement.named_child(0))
        if targets and value is not None:
            yield targets, value
    elif statement.type in ("lexical_declaration", "variable_declaration"):
        for declaration in statement.named_children:
            if declaration.type != "variable_declarator":
                continue
            targets, value = _assignment_chain(unwrap_expression(declaration.child_by_field_name("value")))
            name = declaration.child_by_field_name("name")
            if value is not None and (targets or (name is not None and name.type == "identifier")):
                yield ([name, *targets] if name is not None and name.type == "identifier" else targets), value


class CommonJS(NamedTuple):
    values: tuple[SyntaxNode | None, ...]
    members: dict[str, SyntaxNode]
    flow: _CommonJSFlow | None = None

    @property
    def whole_import(self) -> str:
        """The export used when the module is taken whole."""
        return "default" if self.values else "*"

    @property
    def has_exports(self) -> bool:
        return bool(self.values or self.members or (self.flow is not None and self.flow.writes))

    @property
    def value(self) -> SyntaxNode | None:
        """The value when all paths give the same expression."""
        return self.values[0] if len(self.values) == 1 else None


def _commonjs_path(target: SyntaxNode) -> tuple[str, ...]:
    """The written path to an export, with an empty key for a computed member."""
    root, keys = _member_path(target)
    return (_node_text(root), *keys) if root.type == "identifier" else ()


@dataclass
class _CommonJSFlow:
    marks: Marks
    bound: Callable[[SyntaxNode], Set[str]]
    writes: dict[str, dict[SyntaxNode, tuple[Held, bool]]]
    whole: dict[SyntaxNode, tuple[Held, bool]]
    shadowed: Set[str]
    effects: dict[str, frozenset[Held]] = dataclass_field(default_factory=dict)
    deferred: dict[str, frozenset[Held]] = dataclass_field(default_factory=dict)
    local_members: dict[str, dict[SyntaxNode, tuple[Held, bool]]] = dataclass_field(default_factory=dict)
    local_export: SyntaxNode | None = None
    variables: dict[str, Flow] = dataclass_field(default_factory=dict)
    conditions: dict[SyntaxNode, bool | None] = dataclass_field(default_factory=dict)
    whole_state: Flow | None = None
    language: Language | None = None
    receiver_writes: dict[str, dict[SyntaxNode, tuple[Held, bool]]] = dataclass_field(default_factory=dict)
    own_writes: dict[str, list[tuple[str, SyntaxNode, Held]]] = dataclass_field(default_factory=dict)
    property_reads: dict[str, list[SyntaxNode]] | None = None
    receiver_states: dict[str, Flow] = dataclass_field(default_factory=dict)
    property_states: dict[tuple[Held, str, bool], Flow] = dataclass_field(default_factory=dict)

    def own_member(self, receiver: str, name: str, place: SyntaxNode, *, through_receiver: bool = False) -> frozenset[Held]:
        """The property on the object a loader binding names at this read."""
        if self.property_reads is None:
            grouped: dict[str, list[SyntaxNode]] = defaultdict(list)
            for node in walk(self.marks.root, {"member_expression", "subscript_expression"}, self.language):
                path = _commonjs_path(node)
                if (len(path) == 2 and path[0] == "exports") or (len(path) == 3 and path[:2] == ("module", "exports")):
                    grouped[path[-1]].append(node)
            self.property_reads = grouped
        reads = [site for places in self.property_reads.values() for site in places] if through_receiver else self.property_reads.get(name, ())
        values: set[Held] = set()
        for identity in self._receiver_at(receiver, place, set()):
            if identity.how == "changed":
                values.add(identity)
                continue
            key = identity, name, through_receiver
            if key not in self.property_states:
                writes = {}
                for writer, site, held in (*self.own_writes.get("", ()), *self.own_writes.get(name, ())):
                    receivers = self._receiver_at(writer, site, set())
                    if identity in receivers or Held("changed") in receivers:
                        writes[site] = held, receivers != {identity} or held.how == "computed"
                self.property_states[key] = Flow(
                    self.marks, self.marks.root, "", self.bound, writes=writes, reads=reads, initial=identity,
                    takes_right=lambda site, operator, prior: self.member_takes_right(site, operator, prior, name),
                    condition=self.condition, cannot_throw=self.cannot_throw,
                )
            values.update(self.property_states[key].at(place) or ())
        return frozenset(values)

    def _receiver_at(
        self, receiver: str, place: SyntaxNode, visiting: set[tuple[str, SyntaxNode]],
    ) -> frozenset[Held]:
        key = receiver, place
        if key in visiting:
            return frozenset({Held("changed")})
        if receiver not in self.receiver_states:
            # A copy sees the other receiver at its RHS, even if it is rebound later.
            copies = [
                held.node for writes in self.receiver_writes.values() for held, _ in writes.values()
                if held.node is not None and _commonjs_path(held.node) in (("exports",), ("module", "exports"))
            ]
            reads = [
                *copies,
                *(site for writes in self.own_writes.values() for _, site, _ in writes),
                *(site for places in (self.property_reads or {}).values() for site in places),
            ]
            self.receiver_states[receiver] = Flow(
                self.marks, self.marks.root, "", self.bound, writes=self.receiver_writes.get(receiver, {}), reads=reads,
                takes_right=lambda _, operator, prior: self.takes_right(operator, prior, None),
                initial=Held("loader_object"), condition=self.condition, cannot_throw=self.cannot_throw,
            )
        values: set[Held] = set()
        visiting.add(key)
        for held in self.receiver_states[receiver].at(place) or ():
            if held.how == "whole" and held.node is not None:
                path = _commonjs_path(held.node)
                if path in (("exports",), ("module", "exports")):
                    root, _ = _member_path(held.node)
                    if path[0] not in self.shadowed and binder(root, path[0], self.bound) is None:
                        values.update(self._receiver_at(path[0], held.node, visiting))
                        continue
            values.add(held)
        visiting.remove(key)
        return frozenset(values)

    def whole_flow(self) -> Flow:
        if self.whole_state is None:
            self.whole_state = Flow(
                self.marks, self.marks.root, "", self.bound, writes=self.whole,
                reads=[site for site in self.whole if site.type == "augmented_assignment_expression"],
                takes_right=lambda _, operator, prior: self.takes_right(operator, prior, None),
                initial=Held("loader_object"), condition=self.condition, cannot_throw=self.cannot_throw,
            )
        return self.whole_state

    def final(self, writes: dict[SyntaxNode, tuple[Held, bool]], member: str, initial: Held | None = None) -> frozenset[Held]:
        flow = Flow(
            self.marks, self.marks.root, "", self.bound, writes=writes,
            takes_right=lambda site, operator, prior: self.member_takes_right(site, operator, prior, member),
            initial=initial, condition=self.condition, cannot_throw=self.cannot_throw,
        )
        found = flow.at_last()
        if later := flow.written_later - flow.ends:
            self.deferred[member] = later
        return found

    def cannot_throw(self, body: SyntaxNode) -> bool:
        return all(
            statement.type == "comment" or (
                statement.type == "expression_statement"
                and (site := statement.named_child(0)) is not None
                and site in self.whole
                and site.type == "assignment_expression"
                and (value := self.whole[site][0].node) is not None
                and self.safe_value(value)
            )
            for statement in body.named_children
        )

    def safe_value(self, value: SyntaxNode) -> bool:
        if value.type != "object":
            return self.typeof(value) is not None
        return all(
            part.type == "comment" or (
                part.type in ("pair", "shorthand_property_identifier")
                and _commonjs_copy_key(part)
                and self.safe_value(part.child_by_field_name("value") or part)
            )
            for part in value.named_children
        )

    def condition(self, node: SyntaxNode) -> bool | None:
        if node not in self.conditions:
            self.conditions[node] = self.condition_value(unwrap_expression(node))
        return self.conditions[node]

    def condition_value(self, expression: SyntaxNode | None) -> bool | None:
        if expression is None:
            return None
        if expression.type in ("true", "false"):
            return expression.type == "true"
        if expression.type != "binary_expression":
            return None
        operator = _node_text(expression.child_by_field_name("operator"))
        if operator not in ("==", "===", "!=", "!=="):
            return None
        left = unwrap_expression(expression.child_by_field_name("left"))
        right = unwrap_expression(expression.child_by_field_name("right"))
        if left is not None and left.type == "string":
            left, right = right, left
        if (
            left is None or right is None or right.type != "string"
            or (kind := left.child_by_field_name("operator")) is None or _node_text(kind) != "typeof"
        ):
            return None
        actual = self.typeof(unwrap_expression(left.child_by_field_name("argument")))
        return (actual == _node_text(right)[1:-1]) == operator.startswith("=") if actual is not None else None

    def loader_binding(self, name: str) -> Flow:
        if name not in self.variables:
            initial = None
            if name not in self.shadowed:
                if name in ("module", "exports"):
                    initial = Held("loader_object")
                elif name == "require":
                    initial = Held("loader_function")
            self.variables[name] = Flow(self.marks, self.marks.root, name, self.bound, initial=initial)
        return self.variables[name]

    def typeof(self, value: SyntaxNode | None, depth: int = 0) -> str | None:
        if value is None or depth >= 8:
            return None
        if value.type in (*FUNCTIONS, "class", "class_declaration"):
            return "function"
        if value.type in ("object", "array", "null"):
            return "object"
        if value.type in ("string", "number", "true", "false"):
            return "boolean" if value.type in ("true", "false") else value.type
        if value.type not in ("identifier", "shorthand_property_identifier"):
            return None
        name = _node_text(value)
        if binder(value, name, self.bound) is not None:
            return None
        flow = self.loader_binding(name)
        results = set()
        for prior in flow.at(value) or ():
            if prior.how == "loader_object":
                results.add("object")
            elif prior.how == "loader_function":
                results.add("function")
            elif prior.how == "own" and name in self.marks.hoisted(self.marks.root):
                results.add("function")
            elif prior.how == "declared" and prior.node is not None:
                results.add(self.typeof(unwrap_expression(prior.node.child_by_field_name("value")), depth + 1))
            elif prior.how == "set":
                results.add(self.typeof(unwrap_expression(prior.node), depth + 1))
            else:
                results.add(None)
        return next(iter(results)) if len(results) == 1 else None

    def whole_takes_right(self, site: SyntaxNode, operator: str) -> bool | None:
        prior = self.whole_flow().at(site) or ()
        decisions = {self.takes_right(operator, held, None) for held in prior}
        return next(iter(decisions)) if len(decisions) == 1 else None

    def member_takes_right(self, site: SyntaxNode, operator: str, prior: Held, member: str | None) -> bool | None:
        if site in self.whole:
            return self.whole_takes_right(site, operator)
        return self.takes_right(operator, prior, member)

    def takes_right(self, operator: str, prior: Held, member: str | None) -> bool | None:
        if prior.how == "loader_object":
            return operator == "&&="
        if prior.how == "nothing":
            return operator != "&&="
        value = prior.node if prior.how in ("set", "whole") else None
        if value is not None and prior.how == "whole" and member is not None:
            if value.type != "object":
                return None
            for part in reversed(value.named_children):
                if part.type == "comment":
                    continue
                name = _commonjs_copy_key(part)
                if not name:
                    return None
                if name == member:
                    value = unwrap_expression(part.child_by_field_name("value")) if part.type == "pair" else part
                    break
            else:
                return operator != "&&="
        if value is None:
            return None
        if value.type in (*FUNCTIONS, "object", "array", "class", "class_declaration", "true"):
            return operator == "&&="
        if value.type in ("false", "null"):
            return operator == "||=" or (operator == "??=" and value.type == "null")
        if value.type == "identifier" and _node_text(value) in self.marks.hoisted(self.marks.root):
            flow = Flow(self.marks, self.marks.root, _node_text(value), self.bound)
            if not flow.values:
                return operator == "&&="
        return None

    def member(self, name: str) -> frozenset[Held]:
        if name not in self.effects:
            own = {**self.writes.get("", {}), **self.writes.get(name, {})}
            local = {**self.local_members.get("", {}), **self.local_members.get(name, {})}
            if local:
                first = min(site.start_byte for site in self.whole)
                own = {site: write for site, write in own.items() if site.start_byte >= first}
                self.effects[name] = self.final({**local, **own}, name, Held("whole", self.local_export))
            else:
                self.effects[name] = self.final({**self.whole, **own}, name)
        return self.effects[name]


def _commonjs_copy_key(part: SyntaxNode) -> str:
    return (_node_text(part) if part.type == "shorthand_property_identifier" else _member_name(part)) or ""


def _commonjs_copy_keys(site: SyntaxNode) -> set[str]:
    """Keys written by a copy, with an empty key when its source is read at run time."""
    arguments = site.child_by_field_name("arguments")
    assert arguments is not None
    args = [part for part in arguments.named_children if part.type != "comment"]
    keys = set()
    for source in args[1:]:
        if source.type == "object":
            keys.update(_commonjs_copy_key(part) for part in source.named_children if part.type != "comment")
        else:
            keys.add("")
    return keys


def _symbol_key(target: SyntaxNode, shadowed: Set[str]) -> bool:
    """A built-in Symbol key never names one of the string export properties."""
    key = unwrap_expression(target.child_by_field_name("index"))
    if key is None or key.type != "call_expression":
        return False
    function = unwrap_expression(key.child_by_field_name("function"))
    if function is None or _commonjs_path(function) not in (("Symbol",), ("Symbol", "for")) or "Symbol" in shadowed:
        return False
    owner, _ = _member_path(function)
    return binder(owner, "Symbol") is None


def _commonjs_descriptor_value(descriptor: SyntaxNode) -> Held:
    for part in reversed(descriptor.named_children) if descriptor.type == "object" else ():
        if part.type == "comment":
            continue
        key = _commonjs_copy_key(part)
        value = unwrap_expression(part.child_by_field_name("value")) if part.type == "pair" else part
        if key == "value":
            return Held("set", value)
        if key == "get" and value is not None and value.type in FUNCTIONS:
            returned = ts_shown.returned_by(value)
            return Held("set", returned[0]) if len(returned) == 1 else Held("getter", value)
        if not key:
            break
    return Held("changed")


def _commonjs_mutation(site: SyntaxNode, shadowed: Set[str]) -> tuple[SyntaxNode, dict[str, Held]] | None:
    function = site.child_by_field_name("function")
    args = site.child_by_field_name("arguments")
    if function is None or args is None:
        return None
    owner, names = _member_path(function)
    root = _node_text(owner)
    path = names if root == "globalThis" else [root, *names]
    if len(path) != 2 or path[0] not in ("Object", "Reflect"):
        return None
    if root in shadowed or binder(owner, root) is not None:
        return None
    given = [child for child in args.named_children if child.type != "comment"]
    if len(given) < 2:
        return None
    api, operation = path
    target, source = given[:2]
    if (api, operation) == ("Object", "assign"):
        return target, {name: Held("copy", site) for name in _commonjs_copy_keys(site)}
    if (api, operation) == ("Object", "defineProperties"):
        if source.type != "object":
            return target, {"": Held("changed")}
        return target, {
            _commonjs_copy_key(part): _commonjs_descriptor_value(part.child_by_field_name("value") or part)
            for part in source.named_children if part.type != "comment"
        }
    name = member_key(source) if source.type in ("string", "number") else ""
    if operation == "defineProperty" and len(given) >= 3:
        return target, {name: _commonjs_descriptor_value(given[2])}
    if (api, operation) == ("Reflect", "set") and len(given) == 3:
        return target, {name: Held("set", unwrap_expression(given[2]))}
    if (api, operation) == ("Reflect", "deleteProperty"):
        return target, {name: Held("changed")}
    return None


def _export_write_sites(
    root: SyntaxNode, language: Language | None, shadowed: Set[str],
) -> Iterator[tuple[SyntaxNode, list[SyntaxNode], Held | None, dict[str, Held] | None]]:
    types = {
        "assignment_expression", "augmented_assignment_expression", "update_expression",
        "for_in_statement", "unary_expression", "call_expression",
    }
    for site in walk(root, types, language):
        kind = site.type
        if kind == "call_expression":
            if (mutation := _commonjs_mutation(site, shadowed)) is not None:
                target, properties = mutation
                yield site, [target], None, properties
            continue
        if kind == "unary_expression":
            operator = site.child_by_field_name("operator")
            if operator is None or _node_text(operator) != "delete":
                continue
        target = unwrap_expression(site.child_by_field_name("left") or site.child_by_field_name("argument"))
        if target is None:
            continue
        right = unwrap_expression(site.child_by_field_name("right"))
        if kind == "assignment_expression":
            parent = site.parent
            while parent is not None and parent.type in _TRANSPARENT_EXPRESSIONS:
                parent = parent.parent
            if parent is not None and parent.type == kind and unwrap_expression(parent.child_by_field_name("right")) == site:
                continue
            targets, right = _assignment_chain(site)
            yield site, targets, Held("set", right), None
            continue
        sets = kind == "augmented_assignment_expression" and _node_text(site.child_by_field_name("operator")) in ("&&=", "||=", "??=")
        yield site, [target], Held("set", right) if sets else Held("changed"), None


def commonjs_exports(
    root: SyntaxNode,
    shadowed: Set[str],
    marks: Marks | None = None,
    *,
    language: Language | None = None,
) -> CommonJS:
    """Read actual export writes with the same control flow used for local variables."""
    if b"exports" not in (root.text or b""):
        return CommonJS((), {})
    marks = marks or Marks(root)
    whole, alias = ("module", "exports"), ("exports",)
    writes: dict[str, dict[SyntaxNode, tuple[Held, bool]]] = defaultdict(dict)
    assignments: dict[SyntaxNode, tuple[Held, bool]] = {}
    aliases: dict[SyntaxNode, tuple[Held, bool]] = {}
    alias_members: list[tuple[SyntaxNode, str, Held]] = []
    local_members: dict[str, list[tuple[SyntaxNode, str, Held]]] = defaultdict(list)
    receiver_writes: dict[str, dict[SyntaxNode, tuple[Held, bool]]] = defaultdict(dict)
    own_writes: dict[str, list[tuple[str, SyntaxNode, Held]]] = defaultdict(list)
    for site, targets, held, mutation in _export_write_sites(root, language, shadowed):
        paths = set()
        bindings: dict[str, SyntaxNode | None] = {}
        for left in targets:
            if _symbol_key(left, shadowed):
                continue
            base, keys = _member_path(left)
            local = _node_text(base)
            if base.type != "identifier":
                continue
            commonjs = local in ("exports", "module")
            if commonjs:
                if local in shadowed:
                    continue
                properties = {}
            else:
                properties = (
                    mutation if mutation is not None and not keys else {keys[0]: held} if held is not None and len(keys) == 1 else {}
                )
                if not properties:
                    continue
            if site.type == "assignment_expression":
                if local not in bindings:
                    bindings[local] = binder(site, local)
                bound = bindings[local]
            else:
                bound = binder(base, local)
            if bound is None:
                if commonjs:
                    paths.add((local, *keys))
                else:
                    local_members[local].extend((site, name, write) for name, write in sorted(properties.items()))
        rhs = _commonjs_path(held.node) if held is not None and held.how == "set" and held.node is not None else ()
        replaces = whole in paths and rhs != whole and held is not None
        rebinds = alias in paths and rhs != alias and held is not None
        if replaces and held is not None:
            assignments[site] = (Held("whole", held.node), False)
            receiver_writes["module"][site] = (Held("whole", held.node) if held.how == "set" else held, False)
        if rebinds and held is not None:
            receiver_writes["exports"][site] = (Held("whole", held.node) if held.how == "set" else held, False)
        if replaces or rebinds:
            linked = (whole in paths and alias in paths) or (rhs == whole and alias in paths) or (rhs == alias and whole in paths)
            aliases[site] = (Held("linked" if linked else "detached"), False)
        for path in sorted(paths):
            if mutation is not None and path in (whole, alias):
                properties = mutation
            elif held is not None and path[:-1] in (whole, alias):
                properties = {path[-1]: held}
                path = path[:-1]
            else:
                continue
            for name, write in sorted(properties.items()):
                if not name and write.how == "set":
                    write = Held("computed", write.node)
                own_writes[name].append((path[0], site, write))
                if site in assignments and rhs != alias:
                    # The assignment evaluates the property receiver before it replaces the object.
                    writes[name][site] = assignments[site]
                elif path == whole:
                    writes[name][site] = (write, not name)
                elif path == alias:
                    alias_members.append((site, name, write))
    flow = _CommonJSFlow(
        marks, names_bound_by, writes, assignments, shadowed,
        language=language, receiver_writes=receiver_writes, own_writes=own_writes,
    )
    if alias_members:
        state = Flow(
            marks,
            root,
            "",
            names_bound_by,
            writes=aliases,
            reads=[site for site, _, _ in alias_members],
            condition=flow.condition,
            takes_right=lambda site, operator, _: flow.whole_takes_right(site, operator) if site in assignments else None,
            cannot_throw=flow.cannot_throw,
        )
        for site, name, held in alias_members:
            reaches = state.at(site)
            if reaches is None or any(value.how != "detached" for value in reaches):
                writes[name][site] = (held, not name or reaches is None or Held("detached") in reaches)
    outcomes = flow.whole_flow().at_last() if assignments else frozenset()
    values = (
        tuple(dict.fromkeys(held.node for held in sorted(outcomes, key=lambda item: item.node.start_byte if item.node is not None else -1)))
        if any(held.how == "whole" for held in outcomes)
        else ()
    )
    aliased_members: set[str] = set()
    if len(values) == 1 and (value := values[0]) is not None and value.type == "identifier":
        local = _node_text(value)
        if local_members:
            origins = {name: _stable_commonjs_origin(marks, root, name) for name in local_members.keys() | {local}}
            if (origin := origins[local]) is not None:
                flow.local_export = value
                local_writes: dict[str, dict[SyntaxNode, tuple[Held, bool]]] = defaultdict(dict)
                for receiver, members_for_receiver in local_members.items():
                    if origins[receiver] == origin:
                        for site, name, held in members_for_receiver:
                            local_writes[name][site] = (held, not name)
                            if receiver != local:
                                aliased_members.add(name)
                flow.local_members = local_writes
    members = {}
    for name in sorted((writes.keys() | aliased_members) - {""}):
        states = flow.member(name)
        if len(states) == 1 and (held := next(iter(states))).how == "set" and held.node is not None:
            members[name] = held.node
    if "" not in writes and "" not in flow.local_members and len(values) <= 1:
        for name, node in _commonjs_alias_members(root, shadowed).items():
            if name not in writes and name not in flow.local_members:
                members[name] = node
    return CommonJS(values, members, flow)


def _stable_commonjs_origin(marks: Marks, root: SyntaxNode, name: str) -> str | None:
    """The original module-level variable shared by bindings that keep their initial value."""
    seen: set[str] = set()
    while name not in seen:
        seen.add(name)
        variable = Flow(marks, root, name, names_bound_by)
        if variable.values > 1:
            return None
        if len(variable.declarations) != 1:
            return name
        declaration = variable.declarations[0]
        bound = declaration.child_by_field_name("name")
        value = unwrap_expression(declaration.child_by_field_name("value"))
        if bound is None or bound.type != "identifier" or value is None or value.type != "identifier":
            return name
        other = _node_text(value)
        if binder(value, other) is not None:
            return name
        name = other
    return None


def _commonjs_alias_members(root: SyntaxNode, shadowed: Set[str]) -> dict[str, SyntaxNode]:
    """Properties set through an identifier whose initializer takes the exported object."""
    members: dict[str, SyntaxNode] = {}
    aliases: set[tuple[str, ...]] = set()
    whole, alias = ("module", "exports"), ("exports",)
    linked = "exports" not in shadowed
    for statement in root.named_children:
        if statement.type == "if_statement" and "module" not in shadowed and b"exports" in (statement.text or b""):
            branches = []
            for field in ("consequence", "alternative"):
                branch = statement.child_by_field_name(field)
                if branch is not None and branch.type == "else_clause":
                    branch = branch.named_child(0)
                children = branch.named_children if branch is not None and branch.type == "statement_block" else (branch,)
                given = None
                for child in children:
                    if child is not None:
                        for targets, value in _commonjs_writes(child):
                            if any(_commonjs_path(target) == whole for target in targets):
                                given = value
                branches.append(given)
            if any(value is not None for value in branches):
                members.clear()
                aliases.clear()
                linked = False
            continue
        for targets, value in _commonjs_writes(statement):
            names = {_commonjs_path(target) for target in targets}
            local = {name for name in names if len(name) == 1 and name not in (("module",), alias)}
            right = _commonjs_path(value)
            same_object = right == whole or right in aliases or (linked and right == alias)
            replaces = "module" not in shadowed and whole in names
            if replaces and not same_object:
                members.clear()
                aliases.clear()
                linked = False
            if alias in names and "exports" not in shadowed:
                linked = "module" not in shadowed and (replaces or same_object)
            aliases.difference_update(local)
            if "module" not in shadowed and (replaces or same_object):
                aliases.update(local)
            for path in names:
                if path and path[:-1] in aliases:
                    if path[-1]:
                        members[path[-1]] = value
                    else:
                        members.clear()
    return members


def _default_of(statement: SyntaxNode) -> SyntaxNode | None:
    """What a statement of a module gives as its default: the name in ``export default Card``, ``export { Card as default }``, ``export = Card``
    and ``module.exports = Card``, else what stands there, as in ``export default memo(Card)``."""
    if statement.type == "expression_statement":
        value, is_whole = statement.named_child(0), False
        while value is not None and value.type == "assignment_expression":  # ``exports = module.exports = Card``
            is_whole |= _node_text(value.child_by_field_name("left")) == "module.exports"
            value = value.child_by_field_name("right")
        return value if is_whole and value is not None and value.type == "identifier" else None
    if statement.type != "export_statement":
        return None
    if any(c.type in ("default", "=") for c in statement.children):
        return unwrap_expression(statement.child_by_field_name("value") or statement.named_child(0)) or statement
    for one in (s for c in statement.children if c.type == "export_clause" for s in c.named_children if s.type == "export_specifier"):
        name, alias = one.child_by_field_name("name"), one.child_by_field_name("alias")
        if name is not None and (alias or name).text == b"default":
            return name if alias is not None else one
    return None


def _extract_ts_symbols(
    tree: Any,
    source: bytes,
    file_path: str,
    found: _Found | None = None,
    *,
    typed: bool = False,
) -> tuple[list[Node], list[Edge]]:
    """Extract all symbol nodes and DEFINES edges from a parsed TS tree."""
    nodes: list[Node] = []
    edges: list[Edge] = []
    file_name = Path(file_path).name
    file_node_id = f"{file_path}:{file_name}:File"
    named = _exported_by_name(tree.root_node)
    exported_at = {name: line for name, line in named.items() if line is not None}
    defaults: set[str] = set()
    for child in tree.root_node.children:
        if (one := _default_of(child)) is None or one.type != "identifier":
            continue
        name = _node_text(one)
        defaults.add(name)
        if child.child_by_field_name("source") is None and _exports_a_value(child, one.parent):
            exported_at[name] = child.start_point[0] + 1
    value_exports = set(exported_at)
    found = found if found is not None else found_in(tree, member_writes=True, typed=typed)
    definitions = found.get("definition", ())
    bound_names = functools.cache(names_bound_by)
    assigned, redeclared = _functions_assigned(definitions, found.get("assignment", ()), bound_names)
    aliases = _assigned_aliases(definitions, assigned, bound_names)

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

        elif actual.type in ("lexical_declaration", "variable_declaration"):
            value_nodes, value_edges = _handle_variable_declaration(
                actual, source, file_path, file_node_id, meta_base, value_exports, assigned, redeclared, aliases
            )
            nodes.extend(value_nodes)
            edges.extend(value_edges)

    for node in nodes:
        if (node.name in named or node.name in defaults) and node.kind != NodeKind.METHOD:
            marks = node.metadata or {}
            by_name = node.name in named or (marks["exported"] and not marks["default_export"])
            is_default = node.name in defaults or marks["default_export"]
            node.metadata = {
                **marks,
                "exported": True,
                "default_export": is_default,
                **({NAMED_TOO: True} if by_name and is_default else {}),
            }
    _add_nested_symbols(
        definitions,
        source,
        file_path,
        file_node_id,
        nodes,
        edges,
        exported_at,
        assigned,
        redeclared,
        aliases,
        bound_names,
        found.get("member_assignment", ()),
        () if typed else found.get("member_call", ()),
        typed=typed,
    )
    return nodes, edges


def _exports_a_value(statement: SyntaxNode, specifier: SyntaxNode | None) -> bool:
    """Both a type-only export statement and a type-only specifier export a type, not a value."""
    return all(c.type != "type" for c in statement.children) and (
        specifier is None or specifier.type != "export_specifier" or all(c.type != "type" for c in specifier.children)
    )


def _exported_by_name(root: Any) -> dict[str, int | None]:
    """Each local name listed in an export, with its source line where it exports a value."""
    out: dict[str, int | None] = {}
    for statement in root.children:
        if statement.type != "export_statement" or statement.child_by_field_name("source") is not None:
            continue
        for clause in statement.named_children:
            if clause.type != "export_clause":
                continue
            for specifier in clause.named_children:
                if specifier.type != "export_specifier":
                    continue
                alias = specifier.child_by_field_name("alias")
                local = specifier.child_by_field_name("name")
                if local is None or (alias is not None and alias.text == b"default"):
                    continue
                name = _node_text(local)
                if _exports_a_value(statement, specifier):
                    out[name] = specifier.start_point[0] + 1
                else:
                    out.setdefault(name, None)
    return out


_NESTED = """[
  (function_declaration) @definition (generator_function_declaration) @definition
  (class_declaration) @definition (abstract_class_declaration) @definition
  (variable_declarator name: (identifier)) @definition
  (object (pair) @definition) (object (method_definition) @definition)
  (call_expression arguments: (arguments [(arrow_function) (function_expression) (generator_function)] @definition))
  (class) @definition
]
[(assignment_expression left: [(identifier) (array_pattern) (object_pattern)] right: (_))
 (for_in_statement left: [(identifier) (array_pattern) (object_pattern)] right: (_))
 (augmented_assignment_expression left: (identifier) operator: ["??=" "&&=" "||="] right: (_))] @assignment
"""

_MEMBER_WRITES = """
(assignment_expression left: [(member_expression) (subscript_expression)]) @member_assignment
(call_expression function: [(member_expression) (identifier)]) @member_call
"""


_OBJECT_WRITES = """
(assignment_expression left: [(member_expression) (subscript_expression)] right: (object)) @member_assignment
"""


def _binding_writes(assignments: Sequence[SyntaxNode]) -> Iterator[tuple[str, SyntaxNode, SyntaxNode]]:
    """The names each assignment writes and the expressions it directly gives them."""
    for assignment in assignments:
        left = assignment.child_by_field_name("left")
        right = unwrap_expression(assignment.child_by_field_name("right"))
        if left is None or right is None or assignment.child_by_field_name("kind") is not None:
            continue
        if left.type == "identifier" and assignment.type != "for_in_statement":
            yield _node_text(left), left, right
            continue
        names: set[str] = set()
        pattern_names(left, names)
        for name in names:
            if assignment.type == "assignment_expression":
                if left.type == "array_pattern" and right.type == "array":
                    value = unwrap_expression(array_binding_value(left, name, right))
                    yield name, left, value or assignment
                    continue
                if left.type == "object_pattern" and right.type == "object":
                    value = _function_from_object(left, name, right)
                    yield name, left, value or assignment
                    continue
            if left.type == "identifier" and right.type == "array" and any(child.type == "of" for child in assignment.children):
                functions = [
                    value for element in right.named_children
                    if (value := unwrap_expression(element)) is not None and value.type in _FUNCTION_VALUES
                ]
                if functions:
                    yield from ((name, left, value) for value in functions)
                    continue
            yield name, left, assignment


def _function_from_object(pattern: SyntaxNode, name: str, source: SyntaxNode) -> SyntaxNode | None:
    """The inline function an object literal writes into a simple destructuring target."""
    key = None
    for part in pattern.named_children:
        target = part.child_by_field_name("value") if part.type == "pair_pattern" else part
        if target is not None and target.type in ("identifier", "shorthand_property_identifier_pattern") and _node_text(target) == name:
            key = _static_member(part.child_by_field_name("key")) if part.type == "pair_pattern" else name
    if key is None:
        return None
    for part in reversed(source.named_children):
        if part.type == "spread_element":
            return None
        member = part.child_by_field_name("key") or part.child_by_field_name("name") or part
        if member.type == "computed_property_name" and _static_member(member) is None:
            return None
        if member_key(member) == key:
            value = unwrap_expression(part.child_by_field_name("value")) if part.type == "pair" else None
            return value if value is not None and value.type in _FUNCTION_VALUES else None
    return None


def _static_member(member: SyntaxNode | None) -> str | None:
    if member is not None and member.type == "computed_property_name":
        member = member.named_child(0)
    return member_key(member) if member is not None and member.type in ("property_identifier", "string", "number") else None


def _functions_assigned(
    definitions: Iterable[SyntaxNode], assignments: Sequence[SyntaxNode], bound_names: Callable[[SyntaxNode], set[str]],
) -> tuple[dict[SyntaxNode, list[SyntaxNode]], set[SyntaxNode]]:
    """Assigned values and redeclarations of each mutable binding, by scope rather than spelling."""
    declarations: dict[tuple[SyntaxNode | None, str], list[SyntaxNode]] = defaultdict(list)
    writes = list(_binding_writes(assignments))
    names = {name for name, _, _ in writes}
    for node in definitions:
        parent = node.parent
        if node.type != "variable_declarator" or parent is None or any(child.type == "const" for child in parent.children):
            continue
        name = node.child_by_field_name("name")
        if name is not None and (parent.type == "variable_declaration" or _node_text(name) in names):
            text = _node_text(name)
            key = binder(name, text, bound_names), text
            declarations[key].append(node)
    assigned: dict[SyntaxNode, list[SyntaxNode]] = defaultdict(list)
    redeclared = set()
    for group in declarations.values():
        for declaration in group[1:]:
            redeclared.add(declaration)
            if (value := unwrap_expression(declaration.child_by_field_name("value"))) is not None:
                assigned[group[0]].append(value)
    for text, name, value in writes:
        group = declarations.get((binder(name, text, bound_names), text))
        if group:
            assigned[group[0]].append(value)
    for values in assigned.values():
        values.sort(key=lambda value: value.start_byte)
    return assigned, redeclared


def _assigned_aliases(
    definitions: Iterable[SyntaxNode], assigned: dict[SyntaxNode, list[SyntaxNode]], bound_names: Callable[[SyntaxNode], set[str]],
) -> set[SyntaxNode]:
    """Names assigned more than once that refer to another callable defined in this file."""
    candidates = {
        declaration: tuple(value for value in (declaration.child_by_field_name("value"), *values)
                           if value is not None and value.type == "identifier")
        for declaration, values in assigned.items()
        if len(values) + int(declaration.child_by_field_name("value") is not None) >= 2
    }
    names = {_node_text(value) for values in candidates.values() for value in values}
    if not names:
        return set()
    functions = set()
    for node in definitions:
        if node.type not in ("variable_declarator", "function_declaration", "generator_function_declaration"):
            continue
        name = node.child_by_field_name("name")
        if name is None or (text := _node_text(name)) not in names:
            continue
        value = unwrap_expression(node.child_by_field_name("value")) if node.type == "variable_declarator" else node
        if value is not None and value.type in _FUNCTION_NODES:
            functions.add((binder(name, text, bound_names), text))
    return {
        declaration for declaration, values in candidates.items()
        if any((binder(value, text := _node_text(value), bound_names), text) in functions for value in values)
    }


def _binding_value(
    declarator: SyntaxNode, assigned: dict[SyntaxNode, list[SyntaxNode]],
) -> tuple[SyntaxNode | None, dict[str, list[int]]]:
    value = unwrap_expression(declarator.child_by_field_name("value"))
    if value is not None and function_or_class_value(value) is not None:
        return value, {}
    later = assigned.get(declarator, ())
    first_function = next((other for other in later if other.type in _FUNCTION_VALUES), None)
    if first_function is not None:
        return first_function, {ASSIGNED_FUNCTION_AT: [first_function.start_point.row + 1, first_function.start_point.column]}
    if value is not None:
        return value, {}
    value = next((other for other in later if other.type in (
        *_FUNCTION_VALUES, "class", "object", "call_expression", "new_expression", "identifier", "member_expression",
    )), None)
    if value is None or (value.type == "class" and execution_scope(value) != execution_scope(declarator)):
        return None, {}
    definition = function_or_class_value(value)
    function = definition.definition if definition is not None else None
    if function is None or function.type not in _FUNCTION_VALUES:
        return value, {}
    return value, {ASSIGNED_FUNCTION_AT: [function.start_point.row + 1, function.start_point.column]}


class _AssignedBody(NamedTuple):
    start: int
    qual: str
    function: SyntaxNode
    owner_place: SyntaxNode
    binding: Node
    kind: NodeKind


def _class_namespace(node: SyntaxNode) -> str:
    """The full namespace path of a class declared directly in a namespace body."""
    names = []
    parent = node.parent
    while parent is not None:
        # The grammar wraps a plain nested namespace in an expression statement.
        if parent.type in ("export_statement", "expression_statement"):
            parent = parent.parent
        if parent is None or parent.type != "statement_block":
            break
        module = parent.parent
        if module is None or module.type != "internal_module" or module.child_by_field_name("body") != parent:
            break
        if (name := module.child_by_field_name("name")) is None:
            break
        names.append("".join(_node_text(name).split()))
        parent = module.parent
    return ".".join(reversed(names))


def _add_nested_symbols(
    definitions: Iterable[SyntaxNode], source: bytes, file_path: str, file_id: str, nodes: list[Node], edges: list[Edge],
    exported_at: dict[str, int], assigned: dict[SyntaxNode, list[SyntaxNode]], redeclared: set[SyntaxNode], aliases: set[SyntaxNode],
    bound_names: Callable[[SyntaxNode], set[str]],
    member_assignments: Sequence[SyntaxNode],
    member_calls: Sequence[SyntaxNode],
    *,
    typed: bool,
) -> None:
    """Named functions and classes inside a function become symbols of the definition that holds them, named
    ``outer.inner``, with ``nested_in`` as in Python (pipeline/parser.py). One inside unnamed functions only, as in a
    test's callback, belongs to the file and is named ``inner#1``, by its turn, because a file repeats such names.
    So is a second one of the same name in another block, ``outer.inner#2``. A function written in an object that a function returns
    (``make.save`` for ``return { save() {} }``) or a variable holds (``book.save``) is one of them, with ``member`` in
    its metadata; in a file's own variable it belongs to that variable. One that a call gets, ``app.get("/x", (c) => ...)``, is
    named by that call, see ``_is_handed``, and so is one in an object that a call gets, ``app.route({ url: "/x", handler: (c) => ... })``; not in
    a test file, where the calls of each test are the file's."""
    at = {(n.start_line, n.name): n for n in nodes}
    constants = {n.name: n for n in nodes if n.kind == NodeKind.CONSTANT}
    taken = {n.id.rsplit(":", 2)[1] for n in nodes}
    turns: Counter[str] = Counter()
    around = _Surroundings(at, constants)
    for symbol in nodes:
        around.remember_assigned(symbol)
    late_declarations = {
        value: declaration
        for declaration in assigned
        if declaration.child_by_field_name("value") is None and (value := _binding_value(declaration, assigned)[0]) is not None
    }
    is_test, given = is_ts_test_path(file_path), list[SyntaxNode]()
    pending: list[_AssignedBody] = []
    scheduled: set[SyntaxNode] = set()

    def schedule(declaration: SyntaxNode, symbol: Node) -> None:
        _schedule_assigned_functions(declaration, symbol, assigned[declaration], taken, turns, bound_names, pending, scheduled)

    # A setter may appear before the binding it assigns. Index the binding before its body's members.
    early = {node: min(node.start_byte, values[0].start_byte) for node, values in assigned.items() if values}
    for node in sorted(definitions, key=lambda definition: early.get(definition, definition.start_byte)):
        _emit_assigned_bodies(pending, early.get(node, node.start_byte), around, source, nodes, edges, file_id)
        if node in redeclared:
            continue
        if node.type == "variable_declarator":
            function, value_meta = _binding_value(node, assigned)
            if node in aliases and (function is None or function.type not in _FUNCTION_VALUES):
                function = node
        else:
            function = unwrap_expression(node.child_by_field_name("value")) if node.type == "pair" else node
            value_meta = {}
        if function is None or (function.type not in _FUNCTION_VALUES and function is not node):
            if node in assigned and node.type == "variable_declarator" and node.parent is not None:
                name = node.child_by_field_name("name")
                if name is not None and (symbol := around.declared(node, _node_text(name))) is not None:
                    schedule(node, symbol)
            continue
        assert node.parent is not None  # a definition is never the root of the tree
        if node.type == "class":
            _add_class_value(node, source, file_path, file_id, around, constants, (taken, turns), nodes, edges, at, late_declarations)
            continue
        if node.parent.type == "arguments":
            if not is_test:  # a symbol for each ``it("adds", () => ...)`` makes a graph two or three times as large
                given.append(node)
            continue
        member = node.parent.type == "object"
        name = _member_name(node) if member else _node_text(node.child_by_field_name("name"))
        inside, owner = around.of(node)[:2]
        namespace = _class_namespace(node) if node.type in _CLASS_TYPES else ""
        if name is None or (not member and not namespace and (not inside or (node.start_point[0] + 1, name) in at)):
            if name is not None and node.type == "variable_declarator" and node in assigned:
                if (symbol := around.declared(node, name)) is not None:
                    schedule(node, symbol)
            continue
        path, export_line = (f"{namespace}.{name}" if namespace else name), None
        if member:
            names, holder = _object_place(node.parent, late_declarations)
            path = ".".join([*names, name])
            if holder is None:
                if not is_test and _argument_with(node) is not None:
                    given.append(node)
                continue
            if holder.type == "export_statement":
                export_line = holder.start_point[0] + 1
            elif holder.type != "variable_declarator":
                owner = around.holder_of(holder)
                if owner is None:
                    continue
            else:
                inside, owner = around.of(holder)[:2]
                owner = owner if inside else constants.get(names[0])
                declaration = holder.parent.parent if holder.parent is not None else None
                if declaration is not None and declaration.type == "export_statement" and declaration.parent.type == "program":
                    export_line = declaration.start_point[0] + 1
                elif declaration is not None and declaration.type == "program":
                    export_line = exported_at.get(names[0])
        if owner is not None and owner.kind != NodeKind.CONSTANT:
            qual = f"{owner.id.rsplit(':', 2)[1]}.{path}"
        else:
            qual = by_turn(path, taken, turns, 1) if inside else path
        if qual in taken:  # the same name in another block of the same function
            qual = by_turn(qual, taken, turns, 2)
        taken.add(qual)
        holder_id = owner.id if owner is not None else file_id
        meta = {"exported": False, "default_export": False, "repo": "fe", **value_meta}
        if function.type in _CLASS_TYPES:
            symbol, methods, method_edges = _build_class_node(node, source, file_path, meta, qual)
        else:
            symbol, methods, method_edges = _nested_function(node, function, name, qual, source, file_path, meta), [], []
        assert symbol is not None  # a definition the query finds has a name
        symbol.metadata = {**(symbol.metadata or {}), "nested_in": holder_id, **({"member": True} if member else {})}
        if namespace:
            symbol.metadata["written_at"] = [node.start_point.row + 1, node.start_point.column]
        if export_line is not None:
            symbol.metadata["object_export_line"] = export_line
        nodes.extend((symbol, *methods))
        edges.extend((Edge(source_id=holder_id, target_id=symbol.id, type=EdgeType.DEFINES), *method_edges))
        if node.type == "variable_declarator" and node in assigned:
            around.remember_assigned(symbol)
            schedule(node, symbol)
        for n in (symbol, *methods):
            at.setdefault((n.start_line, n.name), n)
    _emit_assigned_bodies(pending, len(source), around, source, nodes, edges, file_id)
    installed = _add_member_assignments(
        member_assignments,
        member_calls,
        definitions,
        around,
        bound_names,
        source,
        file_path,
        file_id,
        taken,
        turns,
        nodes,
        edges,
        typed=typed,
    )
    is_component = PurePosixPath(file_path).suffix in COMPONENT_EXTENSIONS
    for node in given:  # after all that have a name: each keeps its turn, ``on#1``, also where a call of that name gets a function
        value = unwrap_expression(node.child_by_field_name("value")) if node.type == "pair" else node
        if value in installed:
            continue
        argument = _argument_with(node)
        place, call = around.of(node), _call_around(argument)
        called = around.called(call)
        gets, beside = around.gets(call), around.beside(node)
        if not _is_handed(node, argument, call, called, place, gets, beside):
            continue
        function = unwrap_expression(node.child_by_field_name("value")) if node.type == "pair" else node
        holder = place.symbol
        holder_id = holder.id if holder is not None else file_id
        meta = {"exported": False, "default_export": False, "repo": "fe", "nested_in": holder_id, "handed": function.start_point[1]}
        together = node.parent.id if node.parent is not None and node.parent.type == "object" else node.id
        if (first := around.said_on.get(together)) is not None:  # the texts are the same for all functions of an object
            meta["said_with"] = first
        else:
            meta["said"] = [[*said] for said in _said(argument, call, called, around, beside)]
        if not is_component and (holder is None or holder.kind == NodeKind.CONSTANT):  # in a function only when that runs
            meta["dead_code_root"] = "alive_handed: a call that runs when the file is loaded gets it"
        nodes.append(_handed_function(node, function, gets, called, beside, source, file_path, holder, taken, turns, meta))
        around.said_on.setdefault(together, nodes[-1].id)
        edges.append(Edge(source_id=holder_id, target_id=nodes[-1].id, type=EdgeType.DEFINES))


def _member_path(target: SyntaxNode) -> tuple[SyntaxNode, list[str]]:
    """The holder and statically written keys. An expression key stays a row, but cannot name callers by a guessed key."""
    parts = []
    while target.type in ("member_expression", "subscript_expression"):
        obj = target.child_by_field_name("object")
        key = target.child_by_field_name("property") or target.child_by_field_name("index")
        if obj is None or key is None:
            break
        parts.append(member_key(key) if key.type in ("property_identifier", "private_property_identifier", "string", "number") else "")
        target = unwrap_expression(obj)
    return target, list(reversed(parts))


class _Installation(NamedTuple):
    site: SyntaxNode
    root: SyntaxNode
    keys: list[str]
    value: SyntaxNode
    accessor: str = ""
    objects: tuple[tuple[int, int], ...] = ()
    assigned_at: int | None = None


def _members_written(
    site: SyntaxNode,
    root: SyntaxNode,
    keys: list[str],
    value: SyntaxNode | None,
    objects: tuple[tuple[int, int], ...] = (),
    *,
    assigned_at: int | None = None,
) -> Iterable[_Installation]:
    if value is None:
        return
    if value.type == "object":
        place = (*objects, (len(keys), value.start_byte)) if keys and keys != ["prototype"] else objects
        for prop in value.named_children:
            if (key := _member_name(prop)) is not None:
                written = unwrap_expression(prop.child_by_field_name("value")) if prop.type == "pair" else prop
                at = written.start_byte if site.type == "call_expression" and written is not None and written.type == "identifier" else None
                yield from _members_written(prop, root, [*keys, key], written, place, assigned_at=at)
    else:
        yield _Installation(site, root, keys, value, objects=objects, assigned_at=assigned_at)


def _property_helper(function: SyntaxNode, bound: Callable[[SyntaxNode], set[str]]) -> str | None:
    """A project's helper that installs its third argument on its first, under its second."""
    params = [param.child_by_field_name("pattern") or param for param in parameters(function)]
    if len(params) < 3 or any(param.type != "identifier" for param in params[:3]):
        return None
    owner, key, fn = map(_node_text, params[:3])
    body = function.child_by_field_name("body")
    if body is None or len(statements := [n for n in body.named_children if n.type != "comment"]) != 1:
        return None
    site = statements[0].named_child(0) if statements[0].type == "expression_statement" else None
    if site is None or site.type != "call_expression":
        return None
    called = site.child_by_field_name("function")
    if called is None or _node_text(called) != "Object.defineProperty":
        return None
    obj = called.child_by_field_name("object")
    if obj is None or binder(obj, "Object", bound) is not None:
        return None
    args = site.child_by_field_name("arguments")
    if args is None or len(given := [n for n in args.named_children if n.type != "comment"]) != 3:
        return None
    if [_node_text(value) for value in given[:2]] != [owner, key] or given[2].type != "object":
        return None
    descriptor = given[2].named_children
    modes = {_member_name(prop) for prop in descriptor if prop.type == "pair" and _node_text(prop.child_by_field_name("value")) == fn}
    return next(iter(modes)) if len(modes) == 1 and modes <= {"get", "set", "value"} else None


def _installation_scope(site: SyntaxNode) -> tuple[SyntaxNode, bool]:
    """Where the write runs, and whether straight-line execution reaches it."""
    conditional = False
    node = site
    while node.parent is not None:
        parent = node.parent
        if parent.type in FUNCTIONS:
            wrapper = parent
            while wrapper.parent is not None and wrapper.parent.type == "parenthesized_expression":
                wrapper = wrapper.parent
            call = wrapper.parent
            if call is None or call.type != "call_expression" or call.child_by_field_name("function") != wrapper:
                return parent, not conditional
            node = call
            continue
        if parent.type in (
            "if_statement",
            "else_clause",
            "switch_case",
            "switch_default",
            "ternary_expression",
            "for_statement",
            "for_in_statement",
            "while_statement",
            "do_statement",
            "catch_clause",
            "try_statement",
        ):
            conditional = True
        if parent.type == "binary_expression" and parent.child_by_field_name("right") == node:
            operator = parent.child_by_field_name("operator")
            conditional |= operator is not None and operator.type in ("&&", "||", "??")
        node = parent
    return node, not conditional


def _commonjs_object_at(tree: SyntaxNode, bound: Callable[[SyntaxNode], set[str]]) -> tuple[int, int]:
    """Offsets of the final replacement of module.exports and the last link to exports.

    A later property write to an old object stays on that object.
    """
    replaced, linked = -1, -1
    for statement in tree.named_children:
        for targets, value in _commonjs_writes(statement):
            lefts = {
                text
                for target in targets
                if (text := _node_text(target)) in ("exports", "module.exports")
                and binder(root := _member_path(target)[0], _node_text(root), bound) is None
            }
            right = _node_text(value)
            if "module.exports" in lefts and right != "module.exports":
                replaced = targets[0].start_byte
                if right == "exports" or "exports" in lefts:
                    linked = replaced
            if "exports" in lefts:
                linked = targets[0].start_byte if right == "module.exports" or "module.exports" in lefts else -2
    return replaced, linked


def _add_member_assignments(
    assignments: Sequence[SyntaxNode],
    calls: Sequence[SyntaxNode],
    definitions: Iterable[SyntaxNode],
    around: _Surroundings,
    bound_names: Callable[[SyntaxNode], set[str]],
    source: bytes,
    file_path: str,
    file_id: str,
    taken: set[str],
    turns: Counter[str],
    nodes: list[Node],
    edges: list[Edge],
    *,
    typed: bool,
) -> set[SyntaxNode]:
    if not assignments and not calls:
        return set()
    block_bindings: set[tuple[SyntaxNode | None, str]] = set()
    hoisted: dict[tuple[SyntaxNode | None, str], SyntaxNode | None] = {}
    for node in definitions:
        if node.type not in ("function_declaration", "generator_function_declaration", "variable_declarator"):
            continue
        name = node.child_by_field_name("name")
        if name is None or name.type != "identifier":
            continue
        text = _node_text(name)
        key = binder(name, text, bound_names), text
        if not typed and node.type == "function_declaration" and (outside := block_function_binding(node, bound_names)) is not None:
            block_bindings.add(outside)
        previous = hoisted.setdefault(key, None)
        if node.child_by_field_name("body") is not None and (previous is None or node.start_byte > previous.start_byte):
            hoisted[key] = node
    marks: Marks | None = None
    flows: dict[tuple[SyntaxNode | None, str], Flow] = {}

    @functools.cache
    def function_at(ref: SyntaxNode) -> SyntaxNode | None:
        """A duplicate declaration is hoisted in source order, and a later write takes effect at its use."""
        nonlocal marks
        text = _node_text(ref)
        scope = binder(ref, text, bound_names)
        key = scope, text
        if key not in hoisted or key in block_bindings:
            return None
        if marks is None:
            root = ref
            while root.parent is not None:
                root = root.parent
            marks = Marks(root)
        if key not in flows:
            flows[key] = Flow(marks, scope or marks.root, text, bound_names)
        flow = flows[key]
        if not flow.values:
            return hoisted[key]
        held = flow.at(ref)
        if held is None or len(held) != 1:
            return None
        how, node = next(iter(held))
        if how == "own":
            return hoisted[key]
        if how == "declared" and node is not None:
            node = node.child_by_field_name("value")
        if how in ("declared", "set") and (made := function_or_class_value(node)) is not None:
            return made.definition
        return None
    writers: list[_Installation] = []
    uncertain_export = False
    whole_writes: _CommonJSFlow | None = None
    chain_sites: dict[SyntaxNode, tuple[SyntaxNode, SyntaxNode | None]] = {}
    for site in assignments:
        if site not in chain_sites:
            sites, value = assignment_spine(site)
            chain_sites.update((inner, (site, value)) for inner in sites)

    @functools.cache
    def assignment_binding(site: SyntaxNode, name: str) -> SyntaxNode | None:
        return binder(site, name, bound_names)

    @functools.cache
    def installation_scope(site: SyntaxNode) -> tuple[SyntaxNode, bool]:
        return _installation_scope(site)

    for installation in assignments:
        left = installation.child_by_field_name("left")
        if left is None:
            continue
        anchor, value = chain_sites[installation]
        root, keys = _member_path(left)
        if typed and (installation_scope(anchor)[0].type == "program" or value is None or value.type != "object"):
            continue
        if keys == ["exports"] and _node_text(root) == "module" and assignment_binding(anchor, "module") is None:
            scope, direct = installation_scope(anchor)
            op = installation.child_by_field_name("operator")
            operator = _node_text(op) if op is not None else ""
            if operator in ("&&=", "||=", "??=") and scope.type == "program":
                if whole_writes is None:
                    whole_writes = commonjs_exports(scope, set()).flow
                if whole_writes is not None and whole_writes.whole_takes_right(installation, operator) is False:
                    continue
            uncertain_export |= not direct or scope.type != "program"
        if keys and (len(keys) <= 2 or keys[:2] == ["exports", "prototype"]):
            writers.extend(_members_written(installation, root, keys, value))
    helpers = {}
    for call in calls if b"assign" in source or b"defineProperty" in source else ():
        called = call.child_by_field_name("function")
        args = call.child_by_field_name("arguments")
        if called is None or args is None:
            continue
        given = [node for node in args.named_children if node.type != "comment"]
        if len(given) < 2:
            continue
        root, keys = _member_path(given[0])
        called_root, call_keys = _member_path(called)
        if _node_text(called_root) == "Object" and call_keys == ["assign"]:
            obj = called_root
            if obj is not None and binder(obj, "Object", bound_names) is None:
                for value in given[1:]:
                    if value.type == "object":
                        writers.extend(_members_written(call, root, keys, value))
        elif (
            _node_text(called_root) == "Object"
            and call_keys == ["defineProperty"]
            and binder(called_root, "Object", bound_names) is None
            and len(given) == 3
            and given[1].type in ("string", "number")
            and given[2].type == "object"
        ):
            key = member_key(given[1])
            for pair in given[2].named_children:
                mode = _member_name(pair) if pair.type == "pair" else None
                if mode not in ("get", "set", "value"):
                    continue
                value = unwrap_expression(pair.child_by_field_name("value"))
                if value is not None:
                    writers.append(_Installation(call, root, [*keys, key], value, "" if mode == "value" else mode))
        elif called.type == "identifier" and len(given) == 3 and given[1].type == "string":
            helper = function_at(called)
            if helper is not None:
                if helper not in helpers:
                    helpers[helper] = _property_helper(helper, bound_names)
                if mode := helpers[helper]:
                    writers.append(_Installation(call, root, [*keys, member_key(given[1])], given[2], "" if mode == "value" else mode))
    by_value: dict[SyntaxNode, Node] = {}
    inline_names: dict[SyntaxNode, set[str]] = defaultdict(set)
    inactive_exports = None
    stored = {node.id: node for node in nodes} if writers else {}
    declarations_at = Counter((node.id, node.start_line) for node in nodes) if writers else Counter()
    for writer in writers:
        if writer.keys:
            inline_names[writer.value].add(writer.keys[-1])
    for writer in sorted(writers, key=lambda item: (item.site.end_byte, -item.site.start_byte)):
        installation, root, keys, value, accessor, objects, alias_at = writer
        if not keys or root.type not in ("identifier", "this"):
            continue
        if not objects and len(keys) > 1 and keys[:-1] not in (["prototype"], ["exports"]):
            continue
        made = function_or_class_value(value)
        function = value if value.type == "method_definition" else made.definition if made is not None else None
        written = function is not None and function.type in (*_FUNCTION_VALUES, "method_definition")
        binding = None
        if not written and value.type == "identifier":
            binding = _node_text(value)
            function = function_at(value)
        if function is None or function.type not in _FUNCTION_NODES:
            continue
        name_of_root = _node_text(root)
        is_export = root.type == "identifier" and (name_of_root == "exports" or (name_of_root == "module" and keys[0] == "exports"))
        anchor = chain_sites[installation][0] if installation in chain_sites else installation
        exported = is_export and (
            assignment_binding(anchor, name_of_root) if installation in chain_sites else binder(root, name_of_root, bound_names)
        ) is None
        exports = keys if name_of_root == "exports" else keys[1:] if exported else []
        own_name = _own_name(function)
        whole = exported and not exports
        name = (binding or own_name or _name_of_file(file_path)) if whole else keys[-1] or _node_text(installation)
        holder = around.of(anchor).symbol
        holder_id = holder.id if holder is not None else file_id
        path = exports if exported else [name_of_root, *keys]
        qual = ".".join(part or "[computed]" for part in path) or name
        if holder is not None and not exported:
            qual = f"{holder.id.rsplit(':', 2)[1]}.{qual}"
        scope, direct = installation_scope(anchor)
        export_name = "default" if whole else exports[0] if len(exports) == 1 else ""
        if export_name and scope.type == "program":
            if inactive_exports is None:
                inactive_exports = _commonjs_object_at(scope, bound_names)
            replaced, linked = inactive_exports
            if installation.end_byte < replaced or (name_of_root == "exports" and (linked < replaced or linked == -2)):
                export_name = ""
        else:
            export_name = ""
        direct = direct and not (exported and uncertain_export)
        row = [root.start_byte, keys, export_name, direct, scope.start_byte if scope.type != "program" else None]
        # Keep the exact value in a call so a second pair at the same key still counts as another write.
        if objects or alias_at is not None:
            row.append([list(location) for location in objects])
        if alias_at is not None:
            row.append(alias_at)
        original = None if written else around.holder_of(function)
        if original is not None:
            # A var initializer and a hoisted function can share an ID. Only the last node of that ID is stored.
            if stored.get(original.id, original) is not original or declarations_at[original.id, original.start_line] > 1:
                if function not in by_value:
                    original_qual = by_turn(original.id.rsplit(":", 2)[1], taken, turns, 1)
                    taken.add(original_qual)
                    outer = around.of(function.parent).owner if function.parent is not None else None
                    owner = outer.id if outer is not None and outer.id != original.id else file_id
                    exact = _nested_function(
                        function, function, original_qual.rsplit(".", 1)[-1], original_qual, source, file_path,
                        {"exported": False, "default_export": False, "repo": "fe", "nested_in": owner,
                         ASSIGNED_FUNCTION_AT: [function.start_point.row + 1, function.start_point.column]},
                    )
                    nodes.append(exact)
                    around.remember_assigned(exact)
                    edges.append(Edge(source_id=owner, target_id=exact.id, type=EdgeType.DEFINES))
                    by_value[function] = exact
                original = by_value[function]
            original.metadata = {
                **(original.metadata or {}),
                ASSIGNED_FUNCTION_AT: [function.start_point.row + 1, function.start_point.column],
            }
            if export_name and original.name == name:
                original.metadata.setdefault(MEMBER_INSTALLATIONS, []).append(row)
                original.metadata["exported"] = True
                original.metadata["default_export"] = export_name == "default"
                continue
        if qual in taken:
            qual = by_turn(qual, taken, turns, 2)
        taken.add(qual)
        meta: dict[str, Any] = {
            "exported": bool(export_name),
            "default_export": export_name == "default",
            "repo": "fe",
            "nested_in": holder_id,
            MEMBER_INSTALLATIONS: [row],
        }
        if accessor and accessor != "value":
            meta["accessor"] = accessor
        target = by_value.get(function) if written else original
        if written and target is None:
            meta[ASSIGNED_FUNCTION_AT] = [function.start_point.row + 1, function.start_point.column]
        elif target is not None:
            meta[MEMBER_BODY] = target.id
        symbol = _nested_function(installation, function, name, qual, source, file_path, meta)
        nodes.append(symbol)
        edges.append(Edge(source_id=holder_id, target_id=symbol.id, type=EdgeType.DEFINES))
        if written and target is None:
            by_value[function] = symbol
        elif target is not None and target.id != symbol.id:
            edges.append(Edge(source_id=symbol.id, target_id=target.id, type=EdgeType.REFERENCES))
        if written and own_name and own_name != name and own_name not in inline_names[value]:
            alias_qual = f"{qual}.{own_name}"
            if alias_qual in taken:
                alias_qual = by_turn(alias_qual, taken, turns, 2)
            taken.add(alias_qual)
            alias_meta = {"exported": False, "default_export": False, "repo": "fe", "nested_in": holder_id}
            alias_node = _nested_function(function, function, own_name, alias_qual, source, file_path, alias_meta)
            nodes.append(alias_node)
            edges.extend(
                (
                    Edge(source_id=holder_id, target_id=alias_node.id, type=EdgeType.DEFINES),
                    Edge(source_id=alias_node.id, target_id=symbol.id, type=EdgeType.REFERENCES),
                )
            )
    return set(by_value)


def _schedule_assigned_functions(
    declaration: SyntaxNode, symbol: Node, assigned: list[SyntaxNode], taken: set[str], turns: Counter[str],
    bound_names: Callable[[SyntaxNode], set[str]], pending: list[_AssignedBody], scheduled: set[SyntaxNode],
) -> None:
    initial = unwrap_expression(declaration.child_by_field_name("value"))
    if len(assigned) + int(initial is not None) < 2 or symbol.kind not in (*_DEFINITION_KINDS, NodeKind.CONSTANT):
        return
    meta = dict(symbol.metadata or {})
    meta.pop(ASSIGNED_FUNCTION_AT, None)
    meta[MUTABLE_FUNCTION_AT] = [declaration.start_point.row + 1, declaration.start_point.column]
    passed = [
        [value.start_byte, value.end_byte]
        for value in assigned
        if value.type == "identifier"
        and (scope := binder(value, _node_text(value), bound_names)) is not None
        and scope.type in FUNCTIONS
        and any(
            (pattern := parameter.child_by_field_name("pattern") or parameter).type == "identifier"
            and _node_text(pattern) == _node_text(value)
            for parameter in parameters(scope)
        )
    ]
    if passed:
        meta[MUTABLE_FUNCTION_PARAMETERS] = passed
    symbol.metadata = meta
    name = symbol.id.rsplit(":", 2)[1]
    for function in (initial, *assigned):
        if function is None or function.type not in _FUNCTION_VALUES or function in scheduled:
            continue
        scheduled.add(function)
        qual = by_turn(name, taken, turns, 1)
        taken.add(qual)
        kind = NodeKind.FUNCTION if "nested_in" in meta else _function_kind(_node_text(declaration.child_by_field_name("name")), function)
        owner_place = declaration if function == initial else function
        heapq.heappush(pending, _AssignedBody(function.start_byte, qual, function, owner_place, symbol, kind))


def _emit_assigned_bodies(
    pending: list[_AssignedBody], before: int, around: _Surroundings, source: bytes, nodes: list[Node], edges: list[Edge], file_id: str,
) -> None:
    """Enter an installed body at its source position, after its lexical owner has been indexed."""
    while pending and pending[0].start <= before:
        _, qual, function, owner_place, symbol, kind = heapq.heappop(pending)
        owner = around.of(owner_place).owner
        holder_id = owner.id if owner is not None and owner.id != symbol.id else file_id
        target = _nested_function(function, function, qual.rsplit(".", 1)[-1], qual, source, symbol.file_path, {
            "exported": False, "default_export": False, "repo": "fe", "nested_in": holder_id,
            ASSIGNED_FUNCTION_AT: [function.start_point.row + 1, function.start_point.column],
        }, kind=kind)
        nodes.append(target)
        around.remember_assigned(target)
        edges.append(Edge(source_id=holder_id, target_id=target.id, type=EdgeType.DEFINES))


def _add_class_value(
    node: SyntaxNode,
    source: bytes,
    file_path: str,
    file_id: str,
    around: _Surroundings,
    constants: dict[str, Node],
    names_taken: tuple[set[str], Counter[str]],
    nodes: list[Node],
    edges: list[Edge],
    at: dict[tuple[int | None, str], Node],
    late_declarations: dict[SyntaxNode, SyntaxNode],
) -> None:
    """A class that is written as a value is a symbol with its methods, by the name of what holds it: ``const Shop = class {}``, ``{ Shop: class {} }``,
    ``exports.Shop = class {}``. One that nothing holds has its own name, or ``class``, in the function that gives it back or hands it on:
    ``mix.class`` for ``const mix = (Base) => class extends Base {}``. Where it stands is noted, ``written_at``: a line can have two."""
    names, holder = _class_place(node)
    if node in late_declarations:
        holder = late_declarations[node]
    place = [node.start_point[0] + 1, node.start_point[1]]
    inside, owner = around.of(node)[:2]
    is_export = holder is not None and holder.type in ("export_statement", "assignment_expression")
    if holder is not None and holder.type == "variable_declarator" and not inside and len(names) == 1:
        known = around.declared(holder, names[0])
        if known is not None and known.kind == NodeKind.CLASS:  # ``const Shop = class {}`` of the file
            known.metadata = {**(known.metadata or {}), "written_at": place}
            return
    names = names or [_own_name(node) or (_name_of_file(file_path) if is_export else "class")]
    if owner is None and not inside:
        owner = constants.get(names[0])  # ``const all = { Shop: class {} }``
    path, (taken, turns) = ".".join(names), names_taken
    qual = f"{owner.id.rsplit(':', 2)[1]}.{path}" if owner is not None and owner.kind != NodeKind.CONSTANT else by_turn(path, taken, turns, 1) if inside else path
    if qual in taken:
        qual = by_turn(qual, taken, turns, 2)
    taken.add(qual)
    holder_id = owner.id if owner is not None else file_id
    is_default = holder is not None and holder.type == "export_statement"
    meta = {"exported": is_default, "default_export": is_default, "repo": "fe"}
    symbol, methods, method_edges = _build_class_node(node, source, file_path, meta, qual, names[-1])
    assert symbol is not None  # it has a name
    symbol.metadata = {**(symbol.metadata or {}), "written_at": place, **({"nested_in": holder_id} if holder_id != file_id or inside else {})}
    nodes.extend((symbol, *methods))
    edges.extend((Edge(source_id=holder_id, target_id=symbol.id, type=EdgeType.DEFINES), *method_edges))
    for n in (symbol, *methods):
        at.setdefault((n.start_line, n.name), n)


def _class_place(value: Any) -> tuple[list[str], Any]:
    """The names that lead to a class that is written as a value, and the variable, field, assignment or export that holds it, if one does."""
    names: list[str] = []
    while True:
        while value.parent.type in _TRANSPARENT_EXPRESSIONS:
            value = value.parent
        holder = value.parent
        if holder.type == "pair" and (key := _member_name(holder)) is not None:
            names.insert(0, key)
            value = holder.parent
            continue
        name = holder.child_by_field_name("name")
        if (holder.type == "variable_declarator" and name.type == "identifier") or (holder.type in _FIELDS and name is not None):
            return [member_key(name), *names], holder
        if holder.type == "assignment_expression" and holder.child_by_field_name("right") == value:
            written = _node_text(holder.child_by_field_name("left"))
            if re.fullmatch(r"[\w$]+(\.[\w$]+)*", written) is not None:
                parts = written.removeprefix("module.").split(".")
                return [*parts[parts[0] in ("exports", "this") :], *names], holder
        return names, holder if holder.type == "export_statement" else None


def _own_name(value: Any) -> str:
    """The name that a class has where it is written as a value: ``module.exports = class Shop {}``."""
    name = value.child_by_field_name("name")
    return _node_text(name) if name is not None else ""


def _name_of_file(file_path: str) -> str:
    """What a function is called that a file exports without a name: as TypeScript names the import of one, after the file, or
    after its folder for an ``index`` (``moduleSpecifierToValidIdentifier`` in its services/utilities)."""
    path = Path(file_path)
    stem = path.name.split(".")[0]
    words = re.split(r"[^\w$]+", path.parent.name if stem == "index" and path.parent.name else stem)
    return "".join([words[0], *(w[:1].upper() + w[1:] for w in words[1:])]) or "default"


class _Place(NamedTuple):
    """Where something stands: whether in a function, the nearest symbol that holds it, and that or the constant in whose value it is."""

    inside: bool
    owner: Node | None
    symbol: Node | None


class _Beside(NamedTuple):
    """The texts in an object, each with its key, ``url`` and ``"/x"``, and how they are written in a name. An empty one says nothing."""

    texts: list[tuple[str, Any]]
    written: str


_NOTHING_BESIDE = _Beside([], "")


class _Gets(NamedTuple):
    """What a call gets: the first of it, also as it is written on one line, and the texts."""

    first: Any
    written: str
    texts: list[Any]

    def text_before(self, argument: Any) -> Any:
        return next(iter(self.texts_before(argument)), None)

    def texts_before(self, argument: Any) -> list[Any]:
        return [text for text in self.texts if text.end_byte <= argument.start_byte]


class _Surroundings:
    """What is around the functions of a file. Each place is looked at once: a chain of 1,000 routes, ``app.get("/a", f).get("/b", g)...``, is
    a tree of 2,000 levels, and going up through them for each route took 40 seconds."""

    def __init__(self, at: dict[tuple[int | None, str], Node], constants: dict[str, Node]) -> None:
        self._at = at
        self._assigned: dict[tuple[int, int], Node] = {}
        self._constants = constants
        self._in: dict[int, _Place] = {}  # node -> the place of what stands in it
        self._left_out: dict[int, list[str]] = {}  # a call that gets a function -> what it is called on, see ``called``
        self._gets: dict[int, _Gets] = {}  # a call -> what it gets
        self._beside: dict[int, _Beside] = {}  # an object -> its texts
        self.said_on: dict[int, str] = {}  # an object -> the function in it that the texts are noted on

    def of(self, node: Any) -> _Place:
        way: list[Any] = []
        while (node := node.parent) is not None and node.id not in self._in:
            way.append(node)
        place = self._in[node.id] if node is not None else _Place(False, None, None)
        for node in reversed(way):
            place = self._in[node.id] = self._one_further_in(node, place)
        return place

    def _one_further_in(self, node: Any, place: _Place) -> _Place:
        if node.type in _FUNCTION_VALUES:
            if (holder := self._assigned.get((node.start_point.row + 1, node.start_point.column))) is not None:
                return _Place(True, holder, holder)
            return _Place(True, place.owner, place.symbol if place.owner is not None else None)
        if node.type not in _NAMED_HOLDERS or (name := node.child_by_field_name("key" if node.type == "pair" else "name")) is None:
            return place
        said = member_key(name)
        holder = self._at.get((node.start_point[0] + 1, said))
        in_it = node.type not in _VALUE_HOLDERS and node.type not in _CLASS_TYPES
        if holder is not None and holder.kind in _DEFINITION_KINDS:
            return _Place(in_it, holder, holder)
        constant = self._constants.get(said) if node.type == "variable_declarator" and place == (False, None, None) else None
        return _Place(place.inside or in_it, place.owner, constant or (None if in_it and place.owner is None else place.symbol))

    def declared(self, node: SyntaxNode, name: str) -> Node | None:
        """Find the symbol by its declarator, or by the shared declaration for exported constants."""
        symbol = self._at.get((node.start_point.row + 1, name))
        return symbol if symbol is not None or node.parent is None else self._at.get((node.parent.start_point.row + 1, name))

    def remember_assigned(self, symbol: Node) -> None:
        """Look up a late function by its body as well as by the declaration of its binding."""
        if (at := (symbol.metadata or {}).get(ASSIGNED_FUNCTION_AT)) is not None:
            self._assigned[at[0], at[1]] = symbol

    def holder_of(self, function: Any) -> Node | None:
        """The symbol of a function, whether it was declared, stored in a field or assigned to a binding."""
        while function is not None and (function.type in _FUNCTION_VALUES or function.type in _TRANSPARENT_EXPRESSIONS):
            if (holder := self._assigned.get((function.start_point.row + 1, function.start_point.column))) is not None:
                return holder
            function = function.parent
        if function is None or function.type not in _NAMED_HOLDERS:
            return None
        name = function.child_by_field_name("key" if function.type == "pair" else "name")
        return self._at.get((function.start_point.row + 1, member_key(name))) if name is not None else None

    def gets(self, call: Any) -> _Gets:
        if call.id not in self._gets:
            given = _given(call)
            texts = [each for each in given if each.type in _TEXTS]
            self._gets[call.id] = _Gets(given[0], " ".join(_node_text(given[0]).split()), texts) if given else _Gets(None, "", [])
        return self._gets[call.id]

    def beside(self, function: Any) -> _Beside:
        """The texts that stand in the same object literal as a function."""
        obj = function.parent
        if obj.type != "object":
            return _NOTHING_BESIDE
        if obj.id not in self._beside:
            texts = [
                (member_key(part.child_by_field_name("key")), value)
                for part in obj.named_children
                if part.type == "pair"
                and (value := unwrap_expression(part.child_by_field_name("value"))) is not None
                and value.type in _TEXTS
                and value.named_child_count
            ]
            self._beside[obj.id] = _Beside(texts, f"{{ {', '.join(f'{key}: {_node_text(text)}' for key, text in texts)} }}")
        return self._beside[obj.id]

    def called(self, call: Any) -> list[str]:
        """What a call calls, in parts, with the texts that it says: ``app``, ``.route``, ``("/x")`` and ``.get`` for
        ``app.route("/x").get(f)``. A call before it that gets a function itself is left out: in ``app.get("/x", f).post("/y", g)`` each adds
        to the same ``app``."""
        parts: list[str] = []
        left_out: list[tuple[int, int]] = []  # (call, how many parts there were)
        at = call.child_by_field_name("function")
        while at is not None:
            if at.type == "call_expression" and at.id in self._left_out:
                parts += self._left_out[at.id]
                break
            if at.type == "call_expression":
                given = _given(at)
                at, before = at.child_by_field_name("function"), at
                if any(map(_has_a_function, given)):
                    left_out.append((before.id, len(parts)))
                    at = at.child_by_field_name("object") if at.type == "member_expression" else at
                else:
                    parts.append(f"({next((_node_text(c) for c in given if c.type in _TEXTS), '')})")
            elif at.type == "member_expression":
                parts.append(f".{_node_text(at.child_by_field_name('property'))}")
                at = at.child_by_field_name("object")
            elif at.type in ("parenthesized_expression", "non_null_expression"):
                at = next(iter(at.named_children), None)
            else:
                parts += [_node_text(at)] if at.type in ("identifier", "this", "super") else []
                break
        for one, before in left_out:
            self._left_out[one] = parts[before:]
        return parts[::-1]


def _given(call: Any) -> list[Any]:
    arguments = call.child_by_field_name("arguments")
    return [c for c in arguments.named_children if c.type != "comment"] if arguments is not None else []


def _has_a_function(given: Any) -> bool:
    """Whether what a call gets is a function, or an object with one."""
    if given.type != "object":
        return given.type in _FUNCTION_VALUES
    values = (part.child_by_field_name("value") if part.type == "pair" else part for part in given.named_children)
    return any(value is not None and (value.type in _FUNCTION_VALUES or value.type == "method_definition") for value in values)


def _argument_with(function: Any) -> Any:
    """The argument of a call that a function is, or that has it in an object, also in a list or in another object; None for any other place."""
    at = function
    while at.parent is not None and (at.parent.type in ("object", "pair", "array") or at.parent.type in _TRANSPARENT_EXPRESSIONS):
        at = at.parent
    around = at.parent
    return at if around is not None and around.type == "arguments" and around.parent.type == "call_expression" else None


def _call_around(function: Any) -> Any:
    """The call that a function is written in, through those that wrap it: ``app.get`` for ``app.get("/x", checked((c) => ...))``. A method
    wraps nothing, it runs what it gets on its object: ``log("rows", rows.map((row) => ...))``. Nor does a class that is made with it:
    ``log("rows", new Set(map(rows, (row) => ...)))``."""
    call = function.parent.parent
    while (around := call.parent).type == "arguments" and call.type != "new_expression" and call.child_by_field_name("function").type == "identifier":
        call = around.parent
    return call


def _is_handed(
    function: Any, argument: Any, call: Any, called: list[str], place: _Place, gets: _Gets, beside: _Beside
) -> bool:
    """Whether a function that a call gets has a symbol of its own: only where a text of that call says what it is for, a path or an event,
    ``app.get("/x", (c) => ...)``, or behind Express' ``router.route("/x")``. In an object that is a text under another key of it, ``{ url: "/x",
    handler: (c) => ... }``, or one before the object. Any other is a part of what it stands in: ``text.split(",").map((x) => ...)``,
    ``const load = cache((id) => ...)``, ``sort({ by: (a) => a.size })``."""
    if place.owner is not None and not place.inside:
        return False  # ``const Row = lazy("row", () => <tr />)``: that is ``Row`` itself
    if beside.texts:
        return True
    is_near = function == argument or function.parent == argument  # not what stands deeper in the object: ``store("cart", { actions: { add() {} } })``
    return is_near and (gets.text_before(argument) is not None or _behind_a_route(call, called) is not None)


def _said(
    argument: Any, call: Any, called: list[str], around: _Surroundings, beside: _Beside
) -> list[tuple[str, int, str]]:
    """The texts in question as they are written, their lines and the method that gets them, and those of the calls that this one is written in:
    ``app.on("GET", "/orders", cache.wrap("one", (c) => ...))``, and those beside it in an object: ``{ id: "sum", run: () => ... }``."""
    route = _behind_a_route(call, called) if around.gets(call).text_before(argument) is None else None
    said = [(_node_text(route), route.start_point[0] + 1, called[-1].lstrip("."))] if route is not None else []
    said += [(_node_text(text), text.start_point[0] + 1, called[-1].lstrip(".") if called else "") for _, text in beside.texts]
    at = argument.parent
    while at is not None and at.type in ("call_expression", "arguments", "array", "parenthesized_expression"):
        gets = at.child_by_field_name("function") if at.type == "call_expression" else None
        if gets is not None:
            method = _node_text(gets.child_by_field_name("property") or gets)
            said += [(_node_text(text), text.start_point[0] + 1, method) for text in around.gets(at).texts_before(argument)]
        at = at.parent
    return said


def _behind_a_route(call: Any, called: list[str]) -> Any:
    """The path of ``app.route("/x").get((c) => ...)``, also behind ``.post((c) => ...)``: https://expressjs.com/en/api.html#router.route"""
    at = call if len(called) > 2 and called[-3] == ".route" else None
    while at is not None and at.type == "call_expression":
        if at != call and not any(given.type in _FUNCTION_VALUES for given in _given(at)):
            return next((given for given in _given(at) if given.type in _TEXTS), None)
        at = at.child_by_field_name("function").child_by_field_name("object")
    return None


def _handed_function(
    node: Any,
    function: Any,
    gets: _Gets,
    called: list[str],
    beside: _Beside,
    source: bytes,
    file_path: str,
    holder: Node | None,
    taken: set[str],
    turns: Counter[str],
    meta: dict[str, Any],
) -> Node:
    """The symbol of a function that a call gets. Its name is the call as it is written with its first argument, ``app.get("/x")``; its id
    has the turn among such calls in place of the texts, which may hold anything: not the line, or each line above would rename it. Of the
    calls in between only the first is said: ``program.command("build").action()``. One in an object has its key behind that,
    ``app.route({ url: "/x" }).handler``."""
    first_call = next((n for n, part in enumerate(called) if part[0] == "("), len(called))
    parts = [*called[: first_call + 1], *called[max(first_call + 1, len(called) - 1) :]]
    callee = "".join(part for part in parts if part[0] != "(").lstrip(".") or "call"
    said = "".join(parts).lstrip(".") or callee
    given = gets.written if gets.first.end_byte <= function.start_byte else ""
    if beside.texts and not (given and gets.first.type in _TEXTS):
        given = beside.written
    title = f"{said if len(said) <= _LONGEST_TEXT else callee}({given if len(given) <= _LONGEST_TEXT else given[:_LONGEST_TEXT] + '…'})"
    key = "" if node == function and node.type != "method_definition" else f".{_member_name(node)}"
    path = re.sub(r"[^\w$.]", "_", f"{callee}{key}")
    qual = by_turn(f"{holder.id.rsplit(':', 2)[1]}.{path}" if holder is not None else path, taken, turns, 1)
    taken.add(qual)
    return _nested_function(function, function, f"{title}{key}", qual, source, file_path, meta)


def _member_name(node: Any) -> str | None:
    """The name of a function in an object literal; None for a computed name, a getter and a setter."""
    key = node.child_by_field_name("key" if node.type == "pair" else "name")
    if key is None or any(c.type in ("get", "set") for c in node.children):
        return None
    name = member_key(key)
    return name if key.type == "property_identifier" or name != _node_text(key) else None  # a name that can stand in ``outer.inner``


def _object_place(obj: Any, late_declarations: dict[SyntaxNode, SyntaxNode] | None = None) -> tuple[list[str], Any]:
    """Where an object literal is held: the names that lead to it, and the variable that holds it or the function that
    returns it; None for one that is passed on or stored elsewhere."""
    names: list[str] = []
    while True:
        value = obj
        while value.parent is not None and value.parent.type in _TRANSPARENT_EXPRESSIONS:
            value = value.parent
        holder = value.parent
        if late_declarations is not None:
            holder = late_declarations.get(obj, holder)
        if holder is not None and holder.type == "pair" and (key := _member_name(holder)) is not None:
            names.insert(0, key)
            obj = holder.parent
        elif holder is not None and holder.type == "variable_declarator":
            name = holder.child_by_field_name("name")
            return ([_node_text(name), *names], holder) if name is not None and name.type == "identifier" else ([], None)
        elif holder is not None and holder.type == "export_statement" and _default_of(holder) == obj:
            return ["default", *names], holder
        else:
            return names, _returned_by(obj)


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


def _nested_function(
    node: Any, function: Any, name: str, qual: str, source: bytes, file_path: str, meta: dict[str, Any], *, kind: NodeKind = NodeKind.FUNCTION,
) -> Node:
    params = function.child_by_field_name("parameters") or function.child_by_field_name("parameter")
    return Node(
        id=f"{file_path}:{qual}:{kind}",
        name=name,
        kind=kind,
        file_path=file_path,
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        qualified_name=f"{file_path}:{qual}",
        parameters=_written(params, source) if params is not None else None,
        is_async=any(c.type == "async" for c in function.children),
        source=_capture_source(node, source),
        metadata=meta,
    )


def _function_kind(name: str, function: Any) -> NodeKind:
    if is_hook_name(name):
        return NodeKind.HOOK
    return NodeKind.COMPONENT if _has_jsx_return(function.child_by_field_name("body")) else NodeKind.FUNCTION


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
    parameters = _written(params_node, source) if params_node else None

    src = _capture_source(func_node, source)
    qname = f"{file_path}:{name}"

    kind = _function_kind(name, func_node)

    metadata = dict(meta_base)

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
    name: str = "",
    holder: Any = None,
) -> tuple[Node | None, list[Node], list[Edge]]:
    """Build a Class node plus its Method nodes. ``qual`` is the qualified name of a class inside a function; ``name`` and *holder*: what a class
    that is written as a value is called, and the statement that holds it."""
    name_node = cls_node.child_by_field_name("name")
    if not name_node and not name:
        return None, [], []
    bare_name = name or name_node.text.decode("utf-8", errors="replace")
    cls_name = qual or bare_name
    whole = holder or cls_node
    start_line = whole.start_point[0] + 1
    end_line = whole.end_point[0] + 1
    src = _capture_source(whole, source)
    qname = f"{file_path}:{cls_name}"

    metadata = dict(meta_base)
    if any(clause.type == "extends_clause" for child in cls_node.named_children for clause in child.named_children):
        metadata["has_base"] = True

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
    ids = DefinitionIds(file_path)
    body_node = cls_node.child_by_field_name("body")
    if body_node:
        for member in body_node.children:
            if member.type == "method_definition" or _field_function(member) is not None:
                method = _build_method_node(member, source, file_path, cls_name, meta_base)
                if method:
                    symbol = method.id[len(file_path) + 1 :].removesuffix(f":{NodeKind.METHOD}")
                    method.id, method.qualified_name = ids.add(symbol, NodeKind.METHOD, method.qualified_name)  # `get`, `set` and `static` share names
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
    method_name = member_key(name_node)
    qualified_method_name = f"{class_name}.{method_name}"
    start_line = method_node.start_point[0] + 1
    end_line = method_node.end_point[0] + 1
    function = _field_function(method_node) or method_node
    is_async = any(c.type == "async" for c in function.children)
    is_static = any(c.type == "static" for c in method_node.children)

    params_node = function.child_by_field_name("parameters") or function.child_by_field_name("parameter")
    parameters = _written(params_node, source) if params_node else None

    src = _capture_source(method_node, source)
    qname = f"{file_path}:{qualified_method_name}"

    method_meta = dict(meta_base)
    method_meta["is_static"] = is_static
    if name_node.type == "private_property_identifier" or any(c.type == "accessibility_modifier" and c.text == b"private" for c in method_node.children):
        method_meta["private"] = True  # only the class itself can use it
    if (accessor := next((c.type for c in method_node.children if c.type in ("get", "set")), None)) is not None:
        method_meta["accessor"] = accessor  # reading or setting the member runs it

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


DECLARED = "alive_declared: its code is written elsewhere"


def declared_method(member: Any, source: bytes, owner: Node) -> Node:
    """The Method node of a member that is a function by its declaration alone: a field with a function type
    (``get!: Handler``) or a method of an interface or an abstract class."""
    meta = {k: v for k, v in (owner.metadata or {}).items() if k in ("exported", "default_export")}
    node = _build_method_node(member, source, owner.file_path, owner.name, meta)
    assert node is not None and node.metadata is not None  # a field always has a name
    node.is_test = owner.is_test
    if _field_function(member) is None:
        node.metadata["dead_code_root"] = DECLARED
    return node


def is_declared(method: Node | None) -> bool:
    """Whether a Method node has no code of its own: one of an interface, or an abstract one."""
    return method is not None and (method.metadata or {}).get("dead_code_root") == DECLARED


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


def _handle_variable_declaration(
    lexical_node: Any,
    source: bytes,
    file_path: str,
    file_node_id: str,
    meta_base: dict[str, Any],
    value_exports: set[str],
    assigned: dict[SyntaxNode, list[SyntaxNode]],
    redeclared: set[SyntaxNode],
    aliases: set[SyntaxNode],
) -> tuple[list[Node], list[Edge]]:
    """Handle declarations that define functions, classes, wrappers or named exported values."""
    nodes: list[Node] = []
    edges: list[Edge] = []

    declarations = [child for child in lexical_node.named_children if child.type == "variable_declarator"]
    for var_decl in declarations:
        if var_decl in redeclared:
            continue

        name_node = var_decl.child_by_field_name("name")
        if not name_node:
            continue

        name = name_node.text.decode("utf-8", errors="replace")
        value_node, value_meta = _binding_value(var_decl, assigned)
        defined = function_or_class_value(value_node)
        declaration = lexical_node if len(declarations) == 1 and lexical_node.start_point.row == var_decl.start_point.row else var_decl

        if defined is not None and defined.expression.type == "class" and name_node.type == "identifier":
            cls_node, methods, method_edges = _build_class_node(defined.expression, source, file_path, meta_base, None, name, declaration)
            assert cls_node is not None  # it has a name
            nodes += [cls_node, *methods]
            edges += [Edge(source_id=file_node_id, target_id=cls_node.id, type=EdgeType.DEFINES), *method_edges]

        elif defined is not None and defined.wrapper is None and defined.expression.type in _FUNCTION_VALUES:
            # Arrow function -> Function/Component/Hook node
            value_node = defined.expression
            start_line = declaration.start_point.row + 1
            end_line = declaration.end_point.row + 1
            is_async = any(c.type == "async" for c in value_node.children)
            params_node = value_node.child_by_field_name("parameters")
            parameters = _written(params_node, source) if params_node else None
            src = _capture_source(declaration, source)
            qname = f"{file_path}:{name}"

            kind = _function_kind(name, value_node)

            metadata = {**meta_base, **value_meta}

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

        elif defined is not None and defined.wrapper is not None:
            # memo()/forwardRef() wrappers (other call-valued consts fall through to the Constant branch)
            callee = defined.expression.child_by_field_name("function")
            wrapper_name = defined.wrapper
            if wrapper_name:
                inner_func = defined.definition

                # Determine kind based on inner function
                if inner_func and _has_jsx_return(inner_func.child_by_field_name("body")):
                    kind = NodeKind.COMPONENT
                elif is_hook_name(name):
                    kind = NodeKind.HOOK
                else:
                    kind = NodeKind.FUNCTION

                start_line = declaration.start_point.row + 1
                end_line = declaration.end_point.row + 1
                src = _capture_source(declaration, source)
                qname = f"{file_path}:{name}"

                # Extract params from inner function if available
                parameters = None
                if inner_func:
                    params_node = inner_func.child_by_field_name("parameters")
                    parameters = _written(params_node, source) if params_node else None

                metadata = {**meta_base, **value_meta}
                metadata["wrapper"] = wrapper_name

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
                callee_text = _node_text(callee) if callee is not None else wrapper_name
                wrapper_target_id = f"{file_path}:{callee_text}:Function"
                edges.append(
                    Edge(
                        source_id=new_node.id,
                        target_id=wrapper_target_id,
                        type=EdgeType.CALLS,
                        metadata={"wrapper": wrapper_name, "resolution_tier": "same_file"},
                    )
                )

        elif name_node.type == "identifier" and (
            _CONSTANT_RE.match(name) or meta_base.get("exported") or name in value_exports or var_decl in aliases
        ):
            # ALL_CAPS or exported const -> Constant node
            start_line = lexical_node.start_point[0] + 1
            end_line = lexical_node.end_point[0] + 1
            src = source[lexical_node.start_byte : lexical_node.end_byte].decode("utf-8", errors="replace")
            qname = f"{file_path}:{name}"

            metadata = dict(meta_base)
            if not meta_base.get("exported") and name in value_exports and not _CONSTANT_RE.match(name):
                metadata[LATE_VALUE_EXPORT] = True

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
    """The expression inside ``(x)``, ``x as T``, ``x satisfies T``, ``x!`` and ``<T>x`` (type-only wrappers), and the function that
    ``useCallback(x, [])`` gives back."""
    while node is not None:
        if node.type in _TRANSPARENT_EXPRESSIONS:
            inner = [c for c in node.named_children if c.type not in ("type_arguments", "comment")]
            if not inner:
                break
            node = inner[-1] if node.type == "type_assertion" else inner[0]
        elif (given := handed_back(node)) is not None:
            node = given
        else:
            break
    return node


def handed_back(call: Any) -> Any:
    """The first argument of React's ``useCallback``, which gives back the function that it gets: https://react.dev/reference/react/useCallback.
    None for any other call or expression."""
    fn = call.child_by_field_name("function") if call.type == "call_expression" else None
    of = fn.child_by_field_name("object") if fn is not None and fn.type == "member_expression" else None
    named = fn.child_by_field_name("property") if fn is not None and of is not None else fn
    if named is None or named.text != b"useCallback" or not _is_from_react(of or named):
        return None
    given = call.child_by_field_name("arguments")
    return next((a for a in given.named_children if a.type != "comment"), None) if given is not None else None


def _is_from_react(name: Any) -> bool:
    """Whether an import of the file takes this name from React: ``{ useCallback }``, or ``React`` with all that it has."""
    root = name
    while root.parent is not None:
        root = root.parent
    return name.text in names_from_react(root)


@functools.lru_cache(maxsize=16)  # a file asks for each of its callbacks, more than once
def names_from_react(root: Any) -> frozenset[bytes]:
    """The names that the imports of a file take from React."""
    found: set[bytes] = set()
    for line in root.named_children:
        source = line.child_by_field_name("source") if line.type == "import_statement" else None
        if source is None or _node_text(source).strip("'\"") != "react":
            continue
        for part in (part for clause in line.named_children if clause.type == "import_clause" for part in clause.named_children):
            if part.type == "named_imports":
                specs = (spec for spec in part.named_children if spec.type == "import_specifier")
                names = [spec.child_by_field_name("alias") or spec.child_by_field_name("name") for spec in specs]
            else:  # ``React`` or ``* as React``
                names = [part, *part.named_children]
            found |= {name.text for name in names if name is not None and name.type == "identifier"}
    return frozenset(found)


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


def _extract_imports(tree: Any, source: bytes, found: _Found | None = None) -> list[dict[str, Any]]:
    """Extract import metadata from a TS file for downstream Phase 38.

    Returns a list of dicts with keys: source, specifiers, type_only; ``reexport`` marks ``export ... from``,
    ``deferred`` marks ``import(...)``, which runs only when the code around it does, and ``whole`` a module that is
    used other than by the names of its exports.
    """
    imports: list[dict[str, Any]] = []
    own_require, places = replaces_require(tree.root_node), Places(source)

    for child in tree.root_node.children:
        if child.type == "export_statement" and (reexport := _extract_reexport(child, places)) is not None:
            imports.append(reexport)
            continue
        if child.type != "import_statement":
            continue

        # Detect statement-level type import: import type { ... } from '...'
        stmt_type_only = any(c.type == "type" for c in child.children)

        # ``import all = require("./x")``, as ``const all = require("./x")``
        if (clause := next((c for c in child.named_children if c.type == "import_require_clause"), None)) is not None:
            name = next((_node_text(c) for c in clause.named_children if c.type == "identifier"), "")
            imports.append({
                "source": _node_text(clause.child_by_field_name("source")).strip("'\""),
                "specifiers": [{"name": name, "type_only": stmt_type_only}],
                "type_only": stmt_type_only,
                "loaded_by": "require",
                **_whole(_used_as_a_whole(name, tree.root_node, source)),
            })
            continue

        # Extract source module path
        source_node = child.child_by_field_name("source")
        if not source_node:
            continue
        module_path = source_node.text.decode("utf-8", errors="replace").strip("'\"")

        # Extract specifiers
        specifiers: list[dict[str, Any]] = []
        whole = False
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
                                        "at": places.of(spec_name_node),
                                    })
                    elif clause_child.type == "identifier":
                        # Default import: import Foo from '...'
                        spec_name = clause_child.text.decode("utf-8", errors="replace")
                        specifiers.append({
                            "name": spec_name,
                            "type_only": stmt_type_only,
                            "default": True,
                            "at": places.of(clause_child),
                        })
                    elif clause_child.type == "namespace_import":
                        # Star import: import * as Foo from '...'
                        for ns_child in clause_child.children:
                            if ns_child.type == "identifier":
                                spec_name = ns_child.text.decode("utf-8", errors="replace")
                                specifiers.append({
                                    "name": f"* as {spec_name}",
                                    "type_only": stmt_type_only,
                                    "at": places.of(ns_child),
                                })
                                whole = _used_as_a_whole(spec_name, tree.root_node, source)

        imports.append({
            "source": module_path,
            "specifiers": specifiers,
            "type_only": stmt_type_only,
            "at": places.of(source_node),
            **_whole(whole),
        })

    loads = (found if found is not None else found_in(tree)).get("load", ())
    imports.extend(_extract_loads(loads, tree.root_node, own_require, source, places))
    imports.extend(_types_of_modules(tree, source, places))
    return imports


def _types_of_modules(tree: Tree, source: bytes, places: Places) -> Iterable[dict[str, Any]]:
    """``import("./shop").Order`` in a type: it takes what ``import type { Order } from "./shop"`` takes."""
    for name, module, start in modules_in_types(tree, source):
        taken = name.next_named_sibling
        while taken is not None and taken.type == "comment":
            taken = taken.next_named_sibling
        if taken is not None:
            row = name.start_point.row + source.count(b"\n", name.start_byte, start)
            at = places.at(row, start - source.rfind(b"\n", 0, start) - 1)
            yield {"source": module, "specifiers": [{"name": _node_text(taken), "type_only": True, "at": places.of(taken)}], "type_only": True, "at": at}


def _whole(taken: bool) -> dict[str, bool]:
    return {"whole": True} if taken else {}


def _used_as_a_whole(name: str, inside: Any, source: bytes) -> bool:
    """Whether the variable that stands for a module is used other than for one export or another by its name: ``Object.values(all)``,
    ``{ ...all }``, ``all[key]``. Another variable of that name counts, too: that keeps more alive, never less."""
    clauses = ("namespace_import", "import_require_clause")
    places = (node for node in places_of(name, inside, source) if not declares(node) and node.parent.type not in clauses)
    return not all(map(_says_what_it_takes, places))


def _says_what_it_takes(module: Any) -> bool:
    """Whether the code around a module names the exports that it takes: ``all.quote``, ``all["quote"]``, ``const { quote } = all``."""
    while module.parent.type in ("await_expression", *_TRANSPARENT_EXPRESSIONS):
        module = module.parent
    holder = module.parent
    if holder.type == "subscript_expression":
        index = holder.child_by_field_name("index")
        return holder.child_by_field_name("object") == module and index is not None and index.type == "string"
    if holder.type in _GIVES_A_NAME:
        name = holder.child_by_field_name(_GIVES_A_NAME[holder.type])
        return name == module or _names_every_key(name)
    return holder.type in _MEMBERS or holder.type == "expression_statement"


_MEMBERS = {"member_expression": "property", "nested_identifier": "property", "nested_type_identifier": "name"}
_GIVES_A_NAME = {"variable_declarator": "name", "assignment_expression": "left"}


def _names_every_key(pattern: SyntaxNode | None) -> bool:
    """``{ a, b: c, d = 1 }``, without ``...rest`` and without a computed key."""
    if pattern is None or pattern.type != "object_pattern":
        return False
    keys = [part.child_by_field_name("key") or part for part in pattern.named_children]
    return not any(key.type in ("rest_pattern", "computed_property_name") for key in keys)


def loads_a_whole(load: SyntaxNode, is_require: bool, root: SyntaxNode, source: bytes) -> bool:
    """The same for ``require("./x")`` and for ``import("./x")``, which gives a promise of the module."""
    value, is_module = load, is_require
    while value.parent is not None and value.parent.type in ("await_expression", *_TRANSPARENT_EXPRESSIONS):
        value = value.parent
        is_module |= value.type == "await_expression"
    holder = value.parent
    if holder is None:
        return True
    if not is_module:
        return holder.type != "expression_statement" and not _then_says_what_it_takes(holder, source)
    name = holder.child_by_field_name(_GIVES_A_NAME.get(holder.type, ""))
    if name is not None and name.type == "identifier":
        return _used_as_a_whole(_node_text(name), root, source)
    return not _says_what_it_takes(load)


def _then_says_what_it_takes(holder: SyntaxNode, source: bytes) -> bool:
    """``import("./x").then((m) => m.quote)``, and in a type ``typeof import("./x").quote``. *holder*: what stands around the promise."""
    member, call = holder.child_by_field_name(_MEMBERS.get(holder.type, "")), holder.parent
    if member is None or call is None:
        return False
    if (name := _node_text(member)) != "then":
        return name not in ("catch", "finally")
    given = call.child_by_field_name("arguments") if call.child_by_field_name("function") == holder else None
    then = next((a for a in given.named_children if a.type != "comment"), None) if given is not None else None
    if then is None or then.type not in _FUNCTION_VALUES:
        return False
    taken = next(iter(parameters(then)), None)
    pattern = taken and (taken.child_by_field_name("pattern") or taken)
    if pattern is None:
        return True
    return not _used_as_a_whole(_node_text(pattern), then, source) if pattern.type == "identifier" else _names_every_key(pattern)


def _extract_reexport(stmt: Any, places: Places) -> dict[str, Any] | None:
    """``export { a, b as c } from './m'``, ``export * from './m'`` or ``export * as ns from './m'``."""
    module = stmt.child_by_field_name("source")
    if module is None:
        return None
    type_only = any(c.type == "type" for c in stmt.children)
    specifiers = [
        {"name": _node_text(name), "type_only": type_only or any(c.type == "type" for c in spec.children), "at": places.of(name)}
        for clause in stmt.named_children
        if clause.type == "export_clause"
        for spec in clause.named_children
        if spec.type == "export_specifier" and (name := spec.child_by_field_name("name")) is not None
    ]
    named = any(clause.type == "namespace_export" for clause in stmt.named_children)  # ``* as ns``: who takes ``ns`` is not followed
    return {"source": _node_text(module).strip("'\""), "specifiers": specifiers, "type_only": type_only, "at": places.of(module), "reexport": True, **_whole(named)}


_LOADS = """(call_expression function: (import)) @load
((call_expression function: (identifier) @_called) @load (#eq? @_called "require"))"""


def _extract_loads(loads: Iterable[SyntaxNode], root: SyntaxNode, own_require: bool, source: bytes, places: Places) -> list[dict[str, Any]]:
    """Every ``import('./m')`` and ``require('./m')`` with a fixed specifier, wherever it stands, and the names taken from it:
    ``const { a } = require('./m')``, ``require('./m').a``."""
    out: list[dict[str, Any]] = []
    for node in loads:
        function, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        if function is None or arguments is None:
            continue
        is_require = function.type == "identifier"
        if is_require and (own_require or is_rebound(function)):
            continue
        module = next((a for a in arguments.named_children if a.type != "comment"), None)
        if module is None or module.type not in ("string", "template_string") or any(c.type == "template_substitution" for c in module.children):
            continue
        taken = [{"name": _node_text(name), "type_only": False, "at": places.of(name)} for name in taken_from(node, is_require)]
        record = {"source": _node_text(module).strip("'\"`"), "specifiers": taken, "type_only": False, "at": places.of(module)}
        record["loaded_by"] = "require" if is_require else "import"
        if not is_require or _runs_later(node):
            record["deferred"] = True
        out.append({**record, **_whole(loads_a_whole(node, is_require, root, source))})
    return out


def taken_from(load: SyntaxNode, is_require: bool) -> list[SyntaxNode]:
    """The names that the code around a load takes from the module, where they are written."""
    holder, is_module = load.parent, is_require
    while holder is not None and holder.type in ("await_expression", *_TRANSPARENT_EXPRESSIONS):
        is_module |= holder.type == "await_expression"
        holder = holder.parent
    if holder is None or not is_module:  # ``import("./x").then`` is a member of the promise
        return []
    if holder.type == "member_expression" and (taken := holder.child_by_field_name("property")) is not None:
        return [taken]
    name = holder.child_by_field_name("name") if holder.type == "variable_declarator" else None
    if name is not None and name.type == "identifier" and is_require:
        return [name]  # as for ``import x from``
    return _pattern_keys(name) if name is not None else []


def _runs_later(load: SyntaxNode) -> bool:
    """Whether loading the file may not run it: it stands in a function, or in code that only some runs come to."""
    around = load.parent
    while around is not None and around.type not in FUNCTIONS:
        around = around.parent
    return around is not None or in_one_case_only(load)


def _pattern_keys(pattern: SyntaxNode) -> list[SyntaxNode]:
    """The names ``{ a, b: c }`` takes from a module: ``a`` and ``b``."""
    parts = pattern.children if pattern.type == "object_pattern" else ()
    keys = (p if p.type == "shorthand_property_identifier_pattern" else p.child_by_field_name("key") if p.type == "pair_pattern" else None for p in parts)
    return [key for key in keys if key is not None]


def _node_text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace")


def _written(node: Any, source: bytes) -> str:
    """A part of a file as it stands there, for people to read: the tree can have another name in it (``modules_in_types``)."""
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


_NODE_MODULE = ("module", "node:module")


def replaces_require(root: Any) -> bool:
    """Whether a file has its own top-level ``require``, which then loads no module. One made by Node's
    ``createRequire`` (node:module) does load."""
    if b"require" not in root.text:  # nearly always
        return False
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
    first = next((a for a in arguments.named_children if a.type != "comment"), None) if arguments is not None else None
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
