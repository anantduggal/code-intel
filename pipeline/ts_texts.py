"""The text that an expression of TypeScript or JavaScript gives when the code runs, as far as the code says it: a literal, a template, ``+``, and
a name that stands for one.

The address that a request asks for and the path of the route that answers it are read by this one rule. Who asks says how a name is found: the
tracer of calls for a request (``languages/ts_requests.py``), the bindings of a file for a route (``frameworks/tsindex.py``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, TypeVar

from pipeline.frameworks.route_match import ANY
from pipeline.frameworks.tsast import txt, unescaped
from pipeline.ts_parser import unwrap_expression

if TYPE_CHECKING:
    from tree_sitter import Node

At = TypeVar("At")  # where an expression stands: a module of the tracer, or the path of a file
Declared = Callable[[At, "Node"], "tuple[At, Node] | None"]  # (where, expression) that a name or a member stands for
Beyond = Callable[[At, "Node", int], str]

NAMES = ("identifier", "shorthand_property_identifier")  # the second one is both key and value: ``{ baseURL }``
_STANDS_FOR = (*NAMES, "member_expression")
_MAX_STEPS = 8  # names followed from one to the next: a constant that is another constant's value. The parts of a text do not count
_WHOLE_NUMBER = re.compile(r"0|[1-9]\d{0,14}")  # String(n) gives these as they are written
_EITHER = {"ternary_expression": ("consequence", "alternative"), "binary_expression": ("left", "right")}


def text_of(at: At, node: Node | None, declared: Declared[At], beyond: Beyond[At] | None = None, steps: int = 0) -> str:
    """The text an expression gives, with ANY for each part that is computed when the code runs. *beyond*: what else can be read."""
    node = unwrap_expression(node)
    if node is None or steps > _MAX_STEPS:
        return ANY
    if node.type in ("string", "template_string"):
        out, written = "", ""
        for piece in node.named_children:
            if piece.type == "template_substitution":
                inner = next(iter(piece.named_children), None)
                out, written = out + unescaped(written) + _part(at, inner, declared, beyond, steps), ""
            else:
                written += txt(piece)
        return out + unescaped(written)
    if _is_sum(node):
        parts, out = _summed(node), ""
        beside = is_text(at, parts[1], declared, steps)  # of the first part it is the second one, of any other all that stands before it
        for part in parts:
            if _is_number(at, part, declared, steps) and not beside:
                out += ANY  # of two numbers it is their sum
            else:
                out += _part(at, part, declared, beyond, steps)
            beside = (beside and part is not parts[0]) or is_text(at, part, declared, steps)
        return out
    if node.type == "number" and steps:  # ``const VERSION = 2``
        return _part(at, node, declared, beyond, steps)
    found = declared(at, node) if node.type in _STANDS_FOR else None
    if found is not None:
        return text_of(*found, declared, beyond, steps + 1)
    return beyond(at, node, steps) if beyond is not None else ANY


def _part(at: At, node: Node | None, declared: Declared[At], beyond: Beyond[At] | None, steps: int) -> str:
    """The text of a part of a text, which may be a number: ``/v${2}``."""
    number = unwrap_expression(node)
    if number is not None and number.type == "number":
        return txt(number) if _WHOLE_NUMBER.fullmatch(txt(number)) else ANY
    return text_of(at, node, declared, beyond, steps)


def is_text(at: At, node: Node | None, declared: Declared[At], steps: int = 0) -> bool:
    """Whether an expression is a text, or a list of them, whatever it gives: ``process.env.API ?? "/api"``. A setting of the environment is one:
    https://nodejs.org/api/process.html#processenv."""
    node = unwrap_expression(node)
    if node is None or steps > _MAX_STEPS:
        return False
    if node.type in ("string", "template_string", "regex"):
        return True
    if node.type == "array":
        return any(is_text(at, each, declared, steps) for each in node.named_children)
    if _is_sum(node):
        return any(is_text(at, part, declared, steps) for part in _summed(node))
    if node.type in _EITHER and (node.type != "binary_expression" or _operator(node) in ("??", "||")):
        return any(is_text(at, node.child_by_field_name(side), declared, steps) for side in _EITHER[node.type])
    if node.type not in _STANDS_FOR:
        return False
    found = declared(at, node)
    if found is not None:
        return is_text(*found, declared, steps + 1)
    return node.type == "member_expression" and txt(node.child_by_field_name("object")) == "process.env"


def _is_number(at: At, node: Node | None, declared: Declared[At], steps: int) -> bool:
    node = unwrap_expression(node)
    found = declared(at, node) if node is not None and steps <= _MAX_STEPS and node.type in _STANDS_FOR else None
    return _is_number(*found, declared, steps + 1) if found is not None else node is not None and node.type == "number"


def _operator(node: Node) -> str:
    return txt(node.child_by_field_name("operator"))


def _is_sum(node: Node) -> bool:
    return node.type == "binary_expression" and _operator(node) == "+"


def _summed(node: Node) -> list[Node]:
    """The parts of ``a + b + c`` in their order: a long text is written so, line by line."""
    parts: list[Node] = []
    left: Node | None = node
    while left is not None and _is_sum(left):
        parts += [right] if (right := left.child_by_field_name("right")) is not None else []
        left = unwrap_expression(left.child_by_field_name("left"))
    return [*([left] if left is not None else []), *reversed(parts)]


def constants(scope: Node) -> Iterator[tuple[str, Node]]:
    """(name, value) of each ``const`` that stands directly in a block."""
    for statement in scope.named_children:
        if statement.type == "lexical_declaration" and any(c.type == "const" for c in statement.children):
            for d in statement.named_children:
                if d.type == "variable_declarator" and (value := d.child_by_field_name("value")) is not None:
                    yield txt(d.child_by_field_name("name")), unwrap_expression(value)


def member(holder: Node | None, name: str) -> Node | None:
    """The value that an object literal gives a key, or an enum a member; None when it has none, or when what it spreads may give another."""
    holder, found = unwrap_expression(holder), None
    if holder is not None and holder.type == "enum_declaration":
        holder = holder.child_by_field_name("body")
    elif holder is None or holder.type != "object":
        return None
    for part in holder.named_children if holder is not None else ():
        if part.type == "spread_element":
            found = None
        elif part.type == "pair" and _key(part) == name:
            found = part.child_by_field_name("value")
        elif part.type == "enum_assignment" and txt(part.child_by_field_name("name")).strip("'\"") == name:
            found = part.child_by_field_name("value")
        elif part.type == "shorthand_property_identifier" and txt(part) == name:
            found = part
    return unwrap_expression(found)


def _key(pair: Node) -> str:
    """``api`` of ``api:``, ``"api":`` and ``["api"]:``."""
    key = pair.child_by_field_name("key")
    computed = key.named_children[0] if key is not None and key.type == "computed_property_name" and key.named_children else None
    return txt(computed if computed is not None and computed.type == "string" else key).strip("'\"")


def may_have(options: Node, name: str) -> bool:
    """Whether an object that gives no readable value for a key may still have one: it spreads another, or computes a key."""
    return any(
        part.type == "spread_element" or name in txt(part.child_by_field_name("key") or part).strip("'\"[]").split("(")[0]
        for part in options.named_children
        if part.type != "comment"
    )
