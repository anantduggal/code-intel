"""Read valid TypeScript that tree-sitter-typescript 0.23 rejects.

Its error recovery drops the statements around the error, and with them their symbols and calls. Two forms are known:

* a generic call signature on a line of its own, after a member without a semicolon: ``(): A`` then ``<T>(x: T): B``
  (read as ``A<T>``);
* ``export type * from "./x"`` and ``export type * as ns from "./x"``.

The edits keep every byte position, so nodes keep their line and column.
"""

from __future__ import annotations

import re

from tree_sitter import Node, Parser, Tree

_CALL_SIGNATURE = re.compile(rb"^([ \t]*)[ \t](?=<[\s\w$])", re.MULTILINE)
_EXPORT_TYPE_STAR = re.compile(rb"^([ \t]*export[ \t]+)type(?=[ \t]*\*)", re.MULTILINE)


def parse_ts(parser: Parser, source: bytes) -> Tree:
    """``parser.parse(source)``, or the tree of the edited source when that one has fewer errors."""
    tree = parser.parse(source)
    if not tree.root_node.has_error:
        return tree
    edited = _CALL_SIGNATURE.sub(rb"\1;", _EXPORT_TYPE_STAR.sub(rb"\1    ", source))
    if edited == source:
        return tree
    again = parser.parse(edited)
    return again if _lost(again.root_node) < _lost(tree.root_node) else tree


def _lost(root: Node) -> int:
    """The bytes inside error nodes, plus one for each token the parser had to invent."""
    lost, stack = 0, [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR":
            lost += max(1, node.end_byte - node.start_byte)
        elif node.is_missing:
            lost += 1
        elif node.has_error:
            stack.extend(node.children)
    return lost
