"""What a half-written line takes from the rest of its file: an open brace, and the functions below it stand inside another one, or in no tree
at all, though each of them is there in the text. The rule names no language. It compares two syntax trees of one grammar, that of the
last text without this loss and that of the text now. An error alone is no loss: a grammar can lack a form of valid code."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator

from tree_sitter import Node, Tree

#: What stands where, in a file or a class: the kinds of what is around it, its own kind, and the line that has its name.
_Statement = tuple[tuple[str, ...], str, bytes]


def first_line_of_loss(before: tuple[Tree, bytes], now: tuple[Tree, bytes]) -> int | None:
    """The line of the first error in the text ``now``, where that takes away a statement or a call which still stands in it."""
    root = now[0].root_node
    if not root.has_error or not (_misses_a_statement(before, now) or _misses_a_call(before, now)):
        return None
    return _first_error(root).start_point[0] + 1


def _misses_a_statement(before: tuple[Tree, bytes], now: tuple[Tree, bytes]) -> bool:
    there, lines = set(_statements(*now)), {line.strip() for line in now[1].splitlines()}
    return any(statement not in there and statement[2] in lines for statement in _statements(*before))


def _misses_a_call(before: tuple[Tree, bytes], now: tuple[Tree, bytes]) -> bool:
    called, still = Counter(_calls(*before)), Counter(_calls(*now))
    return any(still[call] < min(times, now[1].count(call)) for call, times in called.items())


def _statements(tree: Tree, source: bytes) -> Iterator[_Statement]:
    lines = source.splitlines()
    left: list[tuple[Node, tuple[str, ...]]] = [(tree.root_node, ())]
    while left:
        around, kinds = left.pop()
        for node in around.named_children:
            if node.is_extra or node.is_error:
                continue
            what = node.child_by_field_name("declaration") or node  # ``export class Box``
            name = what.child_by_field_name("name") or what
            yield kinds, node.type, lines[name.start_point[0]].strip()
            body = what.child_by_field_name("body")
            if body is not None and not any(what.child_by_field_name(field) for field in ("parameters", "declarator")):  # no function
                left.append((body, (*kinds, what.type)))


def _calls(tree: Tree, source: bytes) -> Iterator[bytes]:
    """What stands before the arguments of each call, with the bracket, and the start of each element of JSX."""
    left = [tree.root_node]
    while left:
        node = left.pop()
        if node.is_error:
            continue
        given = node.child_by_field_name("arguments")
        if given is not None and source[given.start_byte : given.start_byte + 1] == b"(":
            yield source[node.start_byte : given.start_byte + 1]
        elif node.type.startswith("jsx_") and (name := node.child_by_field_name("name")) is not None:
            yield b"<" + source[name.start_byte : name.end_byte]
        left += node.named_children


def _first_error(node: Node) -> Node:
    while not (node.is_error or node.is_missing):
        node = next((child for child in node.children if child.has_error or child.is_missing), node.children[0])
    return node
