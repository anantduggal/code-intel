"""Which names a block, a loop, a ``catch`` or a function of a TypeScript or JavaScript file binds, and which code only some runs
come to."""

from __future__ import annotations

import re
from collections.abc import Callable, Set

from tree_sitter import Node

FUNCTIONS = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "function_expression",
        "generator_function",
        "arrow_function",
        "method_definition",
    }
)
CLASSES = frozenset({"class_declaration", "abstract_class_declaration", "class"})
DECLARATIONS = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "class_declaration",
        "abstract_class_declaration",
    }
)
# Subtrees no runtime call can sit in: type syntax, imports, and the name that closes a tag. The walk skips them (and leaves) because its cost is
# per visited node: on TanStack query (510 files) this cut the walk's visits from 142k, with identical edges.
NO_CALLS = frozenset(
    {
        "type_annotation",
        "type_arguments",
        "type_parameters",
        "interface_declaration",
        "type_alias_declaration",
        "import_statement",
        "ambient_declaration",
        "implements_clause",
        "extends_type_clause",
        "type_predicate_annotation",
        "asserts_annotation",
        "comment",
        "predefined_type",
        "jsx_closing_element",
        "type_identifier",
        "nested_type_identifier",
        "generic_type",
        "object_type",
        "union_type",
        "intersection_type",
        "function_type",
        "constructor_type",
        "array_type",
        "tuple_type",
        "readonly_type",
        "lookup_type",
        "index_type_query",
        "conditional_type",
        "literal_type",
        "parenthesized_type",
        "type_query",
        "infer_type",
        "template_literal_type",
    }
)

#: The kind of a named node, and where it begins and ends: no two of a file have the same. A number, ``node.id``, is given again when a tree is gone.
Extent = tuple[str, int, int]


def extent(node: Node) -> Extent:
    return node.type, node.start_byte, node.end_byte


def node_at(root: Node, place: Extent) -> Node:
    """The named node of a file with this extent, in any tree of the same text. By the rules of the grammar no node is all of another one of its kind.
    What the parser puts around broken code can be, an ``ERROR`` in an ``ERROR``: that is an error here, too, and nobody looks for one by its place."""
    kind, start, end = place
    found: list[Node] = []
    if start < end:
        node = root.named_descendant_for_byte_range(start, end)
        while node is not None and (not found or (node.start_byte, node.end_byte) == (start, end)):
            found += [node] if extent(node) == place else []
            node = node.parent
    else:  # a name that the parser puts into broken code, ``const x = ;``: the search from above steps over it
        todo = [root]
        while todo:
            node = todo.pop()
            found += [node] if extent(node) == place else []
            todo += [c for c in node.named_children if c.start_byte <= start <= c.end_byte]
    if len(found) != 1:
        raise LookupError(f"{len(found)} of {kind} from {start} to {end}")
    return found[0]


# The parts of a statement or expression that run whenever it does; its other parts may not. (``do`` runs its body at least once.)
_IN_A_PATH = re.compile(r"[^\s:#.\\]+\Z")  # a name that can stand in ``Outer.inner``
_RUNS_ANYWAY = {
    "if_statement": ("condition",),
    "ternary_expression": ("condition",),
    "while_statement": ("condition",),
    "for_statement": ("initializer", "condition"),
    "for_in_statement": ("right",),
    "switch_statement": ("value",),
    "catch_clause": (),
}
_MAY_STOP = frozenset({"&&", "||", "??", "&&=", "||=", "??="})  # the right side runs only for some values of the left one


def _text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


def member_key(name: Node | None) -> str:
    """The name of a member as symbols write it: ``~run`` for ``'~run'``, ``"~run"`` and ``["~run"]``. A name that would not be read
    as one in ``Schema.name``, and one that only the run knows, stay as the code writes them."""
    written = _text(name)
    if name is not None and name.type == "computed_property_name" and name.named_child_count == 1:
        name = name.named_children[0]
    if name is None or name.type not in ("string", "template_string") or any(c.type == "template_substitution" for c in name.children):
        return written
    inner = _text(name)[1:-1]
    return inner if _IN_A_PATH.match(inner) else written


def pattern_names(p: Node | None, out: set[str]) -> None:
    if p is None:
        return
    t = p.type
    if t in ("identifier", "shorthand_property_identifier_pattern", "undefined"):
        out.add(_text(p))
    elif t == "pair_pattern":
        pattern_names(p.child_by_field_name("value"), out)
    elif t in ("assignment_pattern", "object_assignment_pattern"):
        pattern_names(p.child_by_field_name("left") or next(iter(p.named_children), None), out)
    elif t in ("object_pattern", "array_pattern", "rest_pattern"):
        for c in p.named_children:
            pattern_names(c, out)


def array_binding_value(pattern: Node, name: str, values: Node) -> Node | None:
    """The value of a written list that a name of ``[x, y]`` takes; None when a spread or a default may give another."""
    place = 0
    for c in pattern.children:
        if c.type == "identifier" and _text(c) == name:
            break
        place += c.type == ","
    else:
        return None
    for c in values.children:
        if c.type == "spread_element" or place < 0:
            return None
        if place == 0 and c.is_named and c.type != "comment":
            return c
        place -= c.type == ","
    return None


def _declaration_names(declaration: Node, out: set[str], ready_at: dict[str, int] | None) -> None:
    name = declaration.child_by_field_name("name")
    if ready_at is None:
        pattern_names(name, out)
        return
    names: set[str] = set()
    pattern_names(name, names)
    end = declaration.end_byte
    for bound in names:
        ready_at[bound] = min(ready_at.get(bound, end), end)
    out.update(names)


def block_names(block: Node, ready_at: dict[str, int] | None = None) -> set[str]:
    """Names a block binds, optionally with the end of each variable and function declaration."""
    out: set[str] = set()
    for c in block.named_children:
        if c.type == "export_statement":  # in a namespace
            c = c.child_by_field_name("declaration") or c
        if c.type in ("switch_case", "switch_default"):
            out |= block_names(c, ready_at)
        elif c.type in DECLARATIONS:
            name = _text(c.child_by_field_name("name"))
            out.add(name)
            if ready_at is not None and c.type in FUNCTIONS:
                ready_at[name] = min(ready_at.get(name, c.end_byte), c.end_byte)
        elif c.type == "lexical_declaration":
            for d in c.named_children:
                _declaration_names(d, out, ready_at)
    return out


def var_names(body: Node, ready_at: dict[str, int] | None = None) -> set[str]:
    """Names a function body declares with ``var``, in any block of it but not in nested functions."""
    out: set[str] = set()
    if b"var" not in (body.text or b""):  # nearly always: then its tree has none
        return out
    stack = [body]
    while stack:
        for c in stack.pop().named_children:
            t = c.type
            if not c.named_child_count or t in NO_CALLS or t in FUNCTIONS or t in CLASSES:
                continue  # declarations are never leaves and never sit in type syntax (same filter as the walk)
            if t == "variable_declaration":
                for d in c.named_children:
                    _declaration_names(d, out, ready_at)
            elif t == "for_in_statement" and _text(c.child_by_field_name("kind")) == "var":
                pattern_names(c.child_by_field_name("left"), out)
            stack.append(c)
    return out


def parameters(function: Node) -> list[Node]:
    """The parameters that take an argument: no comment, and no ``this``, which exists for the type checker only."""
    params = function.child_by_field_name("parameters")
    if params is None:
        single = function.child_by_field_name("parameter")
        return [single] if single is not None else []
    return [p for p in params.named_children if p.type != "comment" and _text(p.child_by_field_name("pattern")) != "this"]


def names_bound_by(node: Node) -> set[str]:
    """The names a function (its parameters and ``var``), a block, a loop or a catch declares for itself."""
    names: set[str] = set()
    if node.type in FUNCTIONS:
        for p in parameters(node):
            pattern_names(p.child_by_field_name("pattern") or p, names)
        names |= var_names(node)
    elif node.type in ("statement_block", "switch_body"):
        names = block_names(node)
    elif node.type == "catch_clause":
        pattern_names(node.child_by_field_name("parameter"), names)
    elif node.type == "for_in_statement" and node.child_by_field_name("kind") is not None:
        pattern_names(node.child_by_field_name("left"), names)
    elif node.type == "for_statement":
        for d in (node.child_by_field_name("initializer") or node).named_children:
            pattern_names(d.child_by_field_name("name") if d.type == "variable_declarator" else None, names)
    if node.type in ("function_expression", "class"):
        names.add(_text(node.child_by_field_name("name")))
    return names


def binder(node: Node, name: str, binds: Callable[[Node], Set[str]] = names_bound_by) -> Node | None:
    """What is around a node, below the top level of its file, and binds a name for it. Who asks for many hands in a ``names_bound_by`` that
    keeps its answers."""
    around = node.parent
    while around is not None and around.type != "program":
        if name in binds(around):
            return around
        around = around.parent
    return None


def execution_scope(node: Node) -> Node:
    while node.parent is not None and node.type not in FUNCTIONS:
        node = node.parent
    return node


def block_function_binding(node: Node, binds: Callable[[Node], Set[str]]) -> tuple[Node | None, str] | None:
    """The outer binding that a legacy JavaScript block function can obscure."""
    block = node.parent
    if block is not None and block.type in ("switch_case", "switch_default"):
        block = block.parent
    if block is None or block.type not in ("statement_block", "switch_body"):
        return None
    home = execution_scope(block)
    if block == home.child_by_field_name("body"):
        return None
    name = _text(node.child_by_field_name("name"))
    outside = binder(block, name, binds)
    if (outside is not None and execution_scope(outside) == home) or (outside is None and home.type == "program"):
        return outside, name
    return None


def is_rebound(name: Node) -> bool:
    """Whether something around a name, below the top level of its file, gives it a meaning of its own."""
    return binder(name, _text(name)) is not None


def in_one_case_only(node: Node) -> bool:
    """Whether it stands in a branch, in a loop, or behind ``&&``, ``||`` or ``??``, so that only some runs come to it. Functions around
    it do not count."""
    around = node.parent
    while around is not None:
        sure = _RUNS_ANYWAY.get(around.type)
        if sure is not None and all(around.child_by_field_name(part) != node for part in sure):
            return True
        if _text(around.child_by_field_name("operator")) in _MAY_STOP and around.child_by_field_name("left") != node:
            return True
        node, around = around, around.parent
    return False
