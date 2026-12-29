"""Tree-sitter searches in source order."""

from __future__ import annotations

from collections.abc import Callable
from operator import attrgetter

from tree_sitter import Node, Query, QueryCursor

_START = attrgetter("start_byte")


def captures(query: Query, node: Node, *, select: Callable[[list[Node]], list[Node]] | None = None) -> dict[str, list[Node]]:
    """For each name, select from unordered matches before sorting in walk order, outer before inner even at identical spans."""
    groups = QueryCursor(query).captures(node)
    empty: dict[Node, int] | None = None
    for name, nodes in groups.items():
        if select is not None:
            groups[name] = nodes = select(nodes)
        if len(nodes) < 2:
            continue
        # Most lists have distinct starts. They need neither end positions nor a second pass over pairs.
        if len({n.start_byte for n in nodes}) == len(nodes):
            nodes.sort(key=_START)
            continue
        nodes.sort(key=lambda n: (n.start_byte, -n.end_byte))
        # Only tied spans need a parent lookup. For example, a statement can cover exactly its call.
        i = 0
        while i < len(nodes) - 1:
            first = nodes[i]
            j = i + 1
            while j < len(nodes) and nodes[j].start_byte == first.start_byte and nodes[j].end_byte == first.end_byte:
                j += 1
            if j > i + 1:
                if first.start_byte == first.end_byte:
                    # Two missing braces can share a position without either enclosing the other.
                    if empty is None:
                        empty = _empty_order(node)
                    nodes[i:j] = sorted(nodes[i:j], key=empty.__getitem__)
                else:
                    nodes[i:j] = sorted(nodes[i:j], key=_depth)
            i = j
    return groups


def _depth(node: Node) -> int:
    depth = 0
    while (parent := node.parent) is not None and parent.start_byte == node.start_byte and parent.end_byte == node.end_byte:
        depth += 1
        node = parent
    return depth


def _empty_order(root: Node) -> dict[Node, int]:
    order: dict[Node, int] = {}
    stack = [root]
    while stack:
        node = stack.pop()
        if node.start_byte == node.end_byte:
            order[node] = len(order)
        stack.extend(reversed(node.children))
    return order
