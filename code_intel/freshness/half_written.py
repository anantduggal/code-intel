"""What a half-written line takes from the rest of its file: an open brace, and the functions below it stand inside another one, or in no tree
at all, though each of them is there in the text. The rule names no language. It compares two syntax trees of one grammar, that of the
last text without this loss and that of the text now. An error alone is no loss, and one that was there before is not half written: a
grammar can lack a form of valid code."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator

from tree_sitter import Node, Tree

#: What stands where, in a file or a class: the kinds of what is around it, its own kind, and the line that has its name.
_Statement = tuple[tuple[str, ...], str, bytes]


def first_line_of_loss(before: tuple[Tree, bytes], now: tuple[Tree, bytes]) -> int | None:
    """The half-written line in the text ``now``: there is a new error, and a statement or a call is missing which still stands there."""
    known = Counter(text for _, text in _errors(*before))
    for line, text in _errors(*now):
        if known[text] == 0:
            return _new_line(before[1], now[1], line) if _misses_a_statement(before, now) or _misses_a_call(before, now) else None
        known[text] -= 1
    return None


def _new_line(before: bytes, now: bytes, error: int) -> int:
    """The line of the ``error`` where that is new, else the first one that is: a parser often gives up far from the line that lacks a
    bracket."""
    there, lines = {line.strip() for line in before.splitlines()}, now.splitlines()
    new = [at for at, line in enumerate(lines, 1) if line.strip() not in there]
    return error if error in new or not new else new[0]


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


def _errors(tree: Tree, source: bytes) -> list[tuple[int, bytes]]:
    """The line and its text of each error, from the first on."""
    lines, found, left = source.splitlines(), set[int](), [tree.root_node]
    while left:
        node = left.pop()
        if node.is_error or node.is_missing:
            found.add(node.start_point[0])
        left += [child for child in node.children if child.has_error or child.is_missing or child.is_error]
    return [(at + 1, lines[at].strip() if at < len(lines) else b"") for at in sorted(found)]
