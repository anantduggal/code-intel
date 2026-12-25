"""Whether ``new`` in TypeScript or JavaScript names a class, so that what that one takes is what the call has to give.

``new Cart(1)`` does, and so does a name that stands for it: ``const K = Cart``, ``c: typeof Cart``. A value that only has the type of a constructor,
``c: new (n: number) => Cart``, can be any that takes so much, and a class that takes nothing fits it, too.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from pipeline.ts_scopes import binder

_CLASSES = frozenset({"class_declaration", "abstract_class_declaration"})
_IMPORTS = frozenset({"import_specifier", "import_clause", "namespace_import"})
_PARAMETERS = frozenset({"required_parameter", "optional_parameter"})


def names_a_class(leaf: Any) -> bool:
    """*leaf*: where the name of what is built begins."""
    built = leaf
    while built is not None and built.type != "new_expression":
        built = built.parent
    of, seen = built.child_by_field_name("constructor") if built is not None else None, set[int]()
    while of is not None and of.start_byte not in seen:
        seen.add(of.start_byte)
        if of.type == "member_expression":  # ``shop.Cart`` of ``import * as shop``, and not ``this.kind``
            on = of.child_by_field_name("object")
            return on.type == "identifier" and _given_by(on) is None
        if of.type in ("class", "this"):  # ``this`` is the class in what is static
            return True
        if of.type == "parenthesized_expression":
            of = of.named_children[0]
            continue
        if of.type != "identifier":
            return False
        by = _given_by(of)
        if by is None:
            return True
        if (kind := by.child_by_field_name("type")) is not None:
            return any(n.type == "type_query" for n in _nodes(kind))
        of = by.child_by_field_name("value") if by.type == "variable_declarator" else None
    return False


def _given_by(name: Any) -> Any | None:
    """What gives a name something other than a class where it stands: a variable, a parameter or a pattern. None for a class and an import."""
    root, text, scope = name, _text(name), binder(name, _text(name))
    while root.parent is not None:
        root = root.parent
    for leaf in _nodes(scope or root):
        if leaf.children or _text(leaf) != text or (declared := _declared_by(leaf)) is None or binder(leaf, text) != scope:
            continue
        return None if declared.type in _CLASSES | _IMPORTS or _is_required(declared) else declared
    return scope  # a pattern that nothing here reads, or a name of the file that nothing declares


def _declared_by(leaf: Any) -> Any | None:
    around = leaf.parent
    if around.type in _IMPORTS or (around.type in _CLASSES and around.child_by_field_name("name") == leaf):
        return around
    if around.type == "variable_declarator" and around.child_by_field_name("name") == leaf:
        return around
    if around.type in _PARAMETERS and around.child_by_field_name("pattern") == leaf:
        return around
    if leaf.type != "shorthand_property_identifier_pattern":
        return None
    while around is not None and around.type not in _PARAMETERS | {"variable_declarator"}:
        around = around.parent
    return around


def _is_required(declared: Any) -> bool:
    """``const { Cart } = require("./cart")``, or ``= await import("./cart")``."""
    value = declared.child_by_field_name("value")
    while value is not None and value.type in ("await_expression", "parenthesized_expression"):
        value = value.named_children[0]
    called = value.child_by_field_name("function") if value is not None and value.type == "call_expression" else None
    return called is not None and (called.type == "import" or _text(called) == "require")


def _nodes(node: Any) -> Iterator[Any]:
    todo = [node]
    while todo:
        one = todo.pop()
        yield one
        todo.extend(reversed(one.children))


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", "replace") if node is not None else ""
