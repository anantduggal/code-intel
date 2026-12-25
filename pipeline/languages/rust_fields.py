"""Fields of Rust types, and who reads and sets them: READS and WRITES links, collected where the call tracer finds the type."""

from __future__ import annotations

from typing import TYPE_CHECKING

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.models import Edge

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from tree_sitter import Node

    from code_intel.graph import KnowledgeGraph

_SKIPPED = ("line_comment", "block_comment", "attribute_item")


def one_line(source: str) -> str:
    return " ".join(line.strip() for line in source.splitlines())[:400]


def field_id(owner: str, name: str) -> str:
    """The id of a field of the type with the id ``owner``; a variant's is ``Named.count``, a tuple's ``0``."""
    return f"{owner.rsplit(':', 1)[0]}.{name}:Field"


class FieldLinks:
    """One link for a function and a field, with all its lines and, where it sets the field, what each sets."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        self.graph = graph
        self.links: dict[tuple[str, str, EdgeType], Edge] = {}

    def add(self, caller: str, owners: Iterable[str], name: str, line: int, *, value: str | None = None, possible: bool = False) -> None:
        """``caller`` sets the field to ``value``, or without one reads it. ``possible``: it hands out a way to do so."""
        kind = EdgeType.READS if value is None else EdgeType.WRITES
        for owner in owners:
            target = field_id(owner, name)
            if self.graph.get_node(target) is None:
                continue
            sure = MAY_RUN if possible else 1.0
            link = self.links.setdefault((caller, target, kind), Edge(caller, target, kind, sure, {"language": "rust", "lines": []}))
            link.confidence = max(link.confidence, sure)
            link.metadata["lines"].append(line)
            if value is not None:
                link.metadata.setdefault("values", []).append([line, one_line(value)])

    def publish(self) -> int:
        for link in self.links.values():
            meta = link.metadata
            meta["lines"] = sorted(set(meta["lines"]))
            meta["source_line"] = meta["lines"][0]
            if "values" in meta:
                once = dict.fromkeys((line, value) for line, value in meta["values"])  # a function can be read more than once
                meta["values"] = [list(pair) for pair in sorted(once, key=lambda pair: pair[0])]
            self.graph.add_edge(link)
        return len(self.links)


# what a pattern looks like where it is written as an expression: left of a `=` (Rust Reference, destructuring assignments), or given to a macro
_LIKE_A_PATTERN = frozenset(
    {
        "scoped_identifier",
        "generic_function",
        "call_expression",
        "arguments",
        "tuple_expression",
        "array_expression",
        "struct_expression",
        "field_initializer_list",
        "field_initializer",
        "shorthand_field_initializer",
        "parenthesized_expression",
    }
)


def whole_pattern(node: Node) -> Node:
    """The largest expression around ``node`` that could be a pattern with ``node`` as a part of it: `(Fee(a), b)` for `Fee`."""
    while (up := node.parent) is not None and up.type in _LIKE_A_PATTERN and not _is_macro_call(up):
        called = up.child_by_field_name("function") if up.type == "call_expression" else None
        if called is not None and called.type == "field_expression":  # `rows.map(Fee)` is no pattern
            break
        node = up
    return node


def _is_macro_call(arguments: Node) -> bool:
    """Whether these are the arguments that a macro is given, which the tracer reads as those of a call of `__ci_a`."""
    call = arguments.parent if arguments.type == "arguments" else None
    name = call.child_by_field_name("function") if call is not None else None
    return name is not None and name.text == b"__ci_a"


def assignment(node: Node) -> Node | None:
    """The assignment that sets ``node``, alone or as a part of a pattern: `(a.x, b.y) = ..`, `Order { paid: a.x, .. } = ..`. The
    `name = value` that a macro is given is none: it names a value."""
    left = whole_pattern(node)
    parent = left.parent
    if (
        parent is None
        or parent.type not in ("assignment_expression", "compound_assignment_expr")
        or parent.child_by_field_name("left") != left
    ):
        return None
    return parent


def names_a_value(node: Node) -> bool:
    """Whether ``node`` is a name, or a part of one, in `log!(order.paid = order.paid)`."""
    while (up := node.parent) is not None and up.type == "field_expression" and up.child_by_field_name("value") == node:
        node = up
    return (
        up is not None
        and up.type == "assignment_expression"
        and up.child_by_field_name("left") == node
        and up.parent is not None
        and _is_macro_call(up.parent)
    )


def is_given(node: Node) -> bool:
    """Whether a macro is given the literal or pattern that ``node`` is a part of, alone or as `A | B`, `&A` or `A if guard`: the macro
    decides which of the two it is."""
    whole = whole_pattern(node)
    while (up := whole.parent) is not None and (
        up.type == "reference_expression"
        or (up.type == "binary_expression" and (up.has_error or any(c.type == "|" for c in up.children)))
        or (up.type == "assignment_expression" and up.child_by_field_name("right") == whole)
    ):
        whole = up
    if up is None or up.type == "ERROR" or _is_macro_call(up):
        return True
    name = up.parent.child_by_field_name("name") if up.type == "block" and up.parent is not None else None
    return name is not None and name.text == b"__ci_m"


def is_pattern(node: Node) -> bool:
    """Whether the literal or pattern that ``node`` is a part of can only be a pattern: a `_` in it is no value, nor is a `..` without a
    base at the end of its fields. The `..` of `rows.get(..)` is a range."""
    parts = [whole_pattern(node)]
    while parts:
        part = parts.pop()
        if part.text == b"_" or (part.type == "ERROR" and part.text == b".."):
            return True
        if part.type in _LIKE_A_PATTERN:
            parts.extend(part.children)
    return False


def initializers(literal: Node) -> Iterator[tuple[Node, Node]]:
    """The fields that `Order { paid: 1, total }` sets, each with its value; `..base` sets none by name."""
    body = literal.child_by_field_name("body")
    for part in body.named_children if body is not None else ():
        if part.type == "shorthand_field_initializer":
            name = next((c for c in part.named_children if c.type == "identifier"), None)
            if name is not None:
                yield name, name
        elif part.type == "field_initializer":
            name, value = part.child_by_field_name("field"), part.child_by_field_name("value")
            if name is not None and value is not None:
                yield name, value


def matched(pattern: Node) -> Iterator[tuple[Node, Node]]:
    """The fields that `Order { paid, total: t, .. }` takes out, each with its pattern; `total: _` takes nothing."""
    for part in pattern.named_children:
        name = part.child_by_field_name("name") if part.type == "field_pattern" else None
        if name is not None and not any(c.type == "_" for c in part.children):
            yield name, part.child_by_field_name("pattern") or part


def _held(pattern: Node) -> Node | None:
    """The pattern for what a field holds: `line` in `Some(line)`. None where another type is taken apart."""
    while pattern.type == "tuple_struct_pattern" and pattern.named_child_count == 2:
        if (pattern.named_children[0].text or b"").rsplit(b"::", 1)[-1] not in (b"Some", b"Ok", b"Err"):
            return None
        pattern = pattern.named_children[1]
    return pattern


def name_it_gives(pattern: Node) -> Node | None:
    """The name that a field's pattern gives to the field as it is, `total`, `total: t` or `Some(line)`: not `mut t`, a copy, nor `ref t`."""
    held = _held(pattern)
    if held is None or held.type == "identifier":
        return held
    return held.child_by_field_name("name") if held.type == "field_pattern" and held.child_count == 1 else None


def is_lent(pattern: Node) -> bool:
    """Whether what a field's pattern binds can change the field: `ref mut total`, `Some(ref mut line)`."""
    held = _held(pattern)
    if held is None:
        return False
    pattern = held
    return any(c.type == "ref" for c in pattern.children) and b"mut" in (pattern.text or b"").split()


def arguments(call: Node) -> list[Node]:
    args = call.child_by_field_name("arguments")
    return [c for c in args.named_children if c.type not in _SKIPPED] if args is not None else []
