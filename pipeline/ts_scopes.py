"""Which names a block, a loop, a ``catch`` or a function of a TypeScript or JavaScript file binds, and which code only some runs
come to."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Set

from tree_sitter import Language, Node, Query, QueryCursor, Tree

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
SIGNATURES = frozenset(  # of a function without its code: ``typeof x`` there can name a parameter
    {
        "abstract_method_signature",
        "call_signature",
        "construct_signature",
        "constructor_type",
        "function_signature",
        "function_type",
        "method_signature",
    }
)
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


def block_names(block: Node) -> set[str]:
    """Names a block binds for itself: its ``let``, ``const``, function and class declarations."""
    out: set[str] = set()
    for c in block.named_children:
        if c.type == "export_statement":  # in a namespace
            c = c.child_by_field_name("declaration") or c
        if c.type in ("switch_case", "switch_default"):
            out |= block_names(c)
        elif c.type in DECLARATIONS:
            out.add(_text(c.child_by_field_name("name")))
        elif c.type == "lexical_declaration":
            for d in c.named_children:
                pattern_names(d.child_by_field_name("name"), out)
    return out


def var_names(body: Node) -> set[str]:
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
                    pattern_names(d.child_by_field_name("name"), out)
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
    if node.type in FUNCTIONS or node.type in SIGNATURES:
        for p in parameters(node):
            pattern_names(p.child_by_field_name("pattern") or p, names)
        if node.type in FUNCTIONS:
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


_NAMED_TYPES = """[
  (type_identifier) @used (nested_type_identifier) @used
  (type_query [(identifier) (member_expression)] @used)
  (type_query (instantiation_expression function: [(identifier) (member_expression)] @used))
  (extends_clause value: [(identifier) (member_expression)] @used)
]"""
_DECLARES_A_TYPE = frozenset(
    {
        "class",
        "class_declaration",
        "abstract_class_declaration",
        "interface_declaration",
        "type_alias_declaration",
        "type_parameter",
        "mapped_type_clause",
        "infer_type",
    }
)


@functools.cache
def _types_query(language: Language) -> Query:
    return Query(language, _NAMED_TYPES)


def named_types(tree: Tree) -> list[Node]:
    """Every place of a file that names a type, or a class that another one extends, in the order of the text."""
    found = QueryCursor(_types_query(tree.language)).captures(tree.root_node).get("used", [])
    return sorted({n.id: n for n in found if not _is_part_of_a_name(n)}.values(), key=lambda n: n.start_byte)


def _is_part_of_a_name(node: Node) -> bool:
    """``Item`` in ``types.Item``, and the name that a declaration gives."""
    around = node.parent
    if around is None or around.type == "nested_type_identifier":
        return around is not None
    if around.type == "infer_type":  # ``infer Item extends Shop`` declares the first
        return around.named_children[0] == node
    return around.type in _DECLARES_A_TYPE and around.child_by_field_name("name") == node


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
