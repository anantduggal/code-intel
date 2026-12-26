"""Read valid TypeScript that tree-sitter-typescript 0.23 rejects or reads wrongly.

Its error recovery drops the statements around the error, and with them their symbols and calls. Two forms are known:

* a generic call signature on a line of its own, after a member without a semicolon: ``(): A`` then ``<T>(x: T): B``
  (read as ``A<T>``);
* ``export type * from "./x"`` and ``export type * as ns from "./x"``.

The edits keep every byte position, so nodes keep their line and column.

It also puts an operator before a call with type arguments inside the call: ``await query<User>(id)`` is read as
``(await query)<User>(id)``. ``called``, ``calling`` and ``prefixed`` say what such a call calls, and what the operator is for.
"""

from __future__ import annotations

import functools
import re

from tree_sitter import Language, Node, Parser, Query, QueryCursor, Tree

from pipeline.languages.ts_builtins import WRITES_FIRST_ARGUMENT

_CALL_SIGNATURE = re.compile(rb"^([ \t]*)[ \t](?=<[\s\w$])", re.MULTILINE)
_EXPORT_TYPE_STAR = re.compile(rb"^([ \t]*export[ \t]+)type(?=[ \t]*\*)", re.MULTILINE)
_ENDS_A_LINE = rb"\xe2\x80[\xa8\xa9]"  # U+2028 and U+2029, beside LF and CR: https://tc39.es/ecma262/#sec-line-terminators
# A comment is read to its end in one way only: with a second one, as by ``.*?``, a few comments in brackets that do not close take hours.
COMMENT = rb"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/|//(?:[^\n\r\xe2]|(?!" + _ENDS_A_LINE + rb")\xe2)*(?=[\n\r]|" + _ENDS_A_LINE + rb"|\Z)"
GAP = rb"(?:\s|" + _ENDS_A_LINE + rb"|" + COMMENT + rb")*"  # what may stand between two words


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


_PREFIXED = frozenset({"await_expression", "unary_expression", "update_expression", "binary_expression"})


def called(call: Node) -> Node | None:
    """What a call calls. An operator that the code itself puts there stands in brackets, in a node of its own."""
    fn = call.child_by_field_name("function")
    while fn is not None and fn.type in _PREFIXED:
        fn = fn.named_children[-1]
    return fn


def calling(fn: Node) -> Node | None:
    """The call that calls an expression: the other way round."""
    around = fn.parent
    while around is not None and around.type in _PREFIXED:
        around = around.parent
    return around if around is not None and around.type == "call_expression" and called(around) == fn else None


def marked(tree: Tree) -> dict[str, list[Node]]:
    """What the call tracer has to know of a whole file before it follows its first line, asked in one go: each ``call`` with an
    operator inside (:func:`prefixed`), what a value is ``assigned`` to outside of a declaration (``x = 1``, ``x ??= 1``, ``[x] = y``,
    ``for (x of y)``), each call that may be a ``writer`` of members, by its name: ``Object.assign(x, y)``,
    and each ``check``: ``x instanceof Box``."""
    return QueryCursor(_marked_query(tree.language)).captures(tree.root_node)


def prefixed(calls: list[Node]) -> dict[tuple[int, int, str], bool]:
    """Where the expressions stand that such an operator is really written before, ``await query<User>(id).first()`` as a
    whole, as (start, end, type); True where every operator is ``await``."""
    found = {}
    for call in calls:
        fn, only_awaits = call.child_by_field_name("function"), True
        while fn is not None and fn.type in _PREFIXED:
            only_awaits = only_awaits and fn.type == "await_expression"
            fn = fn.named_children[-1]
        whole = call
        while (around := whole.parent) is not None and around.type in POSTFIX and around.named_children[0] == whole:
            whole = around
        if around is not None and around.type in _PREFIXED and around.parent is not None and around.parent.type == "non_null_expression":
            only_awaits = False  # ``shop ?? await load<Shop>()!.open()``: the grammar ends it at the ``!``, before its end
        found[whole.start_byte, whole.end_byte, whole.type] = only_awaits
    return found


POSTFIX = frozenset({"call_expression", "member_expression", "subscript_expression", "non_null_expression"})


@functools.cache
def _marked_query(language: Language) -> Query:
    calls = "(call_expression function: [" + " ".join(f"({kind})" for kind in sorted(_PREFIXED)) + "]) @call"
    assignments = "[(assignment_expression left: (_) @assigned) (augmented_assignment_expression left: (_) @assigned)]"
    names = " ".join(f'"{name.partition(".")[2]}"' for name in sorted(WRITES_FIRST_ARGUMENT))
    writers = f"((call_expression function: (member_expression property: (_) @named)) @writer (#any-of? @named {names}))"
    checks = '(binary_expression operator: "instanceof") @check'
    return Query(language, f"{calls} {assignments} (for_in_statement !kind left: (_) @assigned) {writers} {checks}")
