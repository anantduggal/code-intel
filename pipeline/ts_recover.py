"""Read valid TypeScript that tree-sitter-typescript 0.23 rejects or reads wrongly.

Its error recovery drops the statements around the error, and with them their symbols and calls. Two forms are known:

* a generic call signature on a line of its own, after a member without a semicolon: ``(): A`` then ``<T>(x: T): B``
  (read as ``A<T>``);
* ``export type * from "./x"`` and ``export type * as ns from "./x"``.

A third form is a type of another module, ``import("./shop").Order``: the grammar reads it alone, but not as a part of a type
(``import("./shop").Order[]``), and it reads a call where nothing is called. It is the ``Order`` of a namespace import, so a name
stands for the module in the tree: ``modules_in_types`` says for which.

The edits keep every byte position, so nodes keep their line and column. What the graph shows is taken from the source, not from the tree.

It also puts an operator before a call with type arguments inside the call: ``await query<User>(id)`` is read as
``(await query)<User>(id)``. ``called``, ``calling`` and ``prefixed`` say what such a call calls, and what the operator is for.
"""

from __future__ import annotations

import functools
import itertools
import re
from collections.abc import Iterator

from tree_sitter import Language, Node, Parser, Query, Tree

from pipeline.languages.ts_builtins import WRITES_FIRST_ARGUMENT
from pipeline.parse_cache import cached_parse
from pipeline.syntax_search import captures

_CALL_SIGNATURE = re.compile(rb"^([ \t]*)[ \t](?=<[\s\w$])", re.MULTILINE)
_EXPORT_TYPE_STAR = re.compile(rb"^([ \t]*export[ \t]+)type(?=[ \t]*\*)", re.MULTILINE)
_ENDS_A_LINE = rb"\xe2\x80[\xa8\xa9]"  # U+2028 and U+2029, beside LF and CR: https://tc39.es/ecma262/#sec-line-terminators
# A comment is read to its end in one way only: with a second one, as by ``.*?``, a few comments in brackets that do not close take hours.
COMMENT = rb"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/|//(?:[^\n\r\xe2]|(?!" + _ENDS_A_LINE + rb")\xe2)*(?=[\n\r]|" + _ENDS_A_LINE + rb"|\Z)"
GAP = rb"(?:\s|" + _ENDS_A_LINE + rb"|" + COMMENT + rb")*"  # what may stand between two words
_STRING = rb""""[^"\n]*"|'[^'\n]*'"""
_STRING_OR_COMMENT = re.compile(_STRING + rb"|" + COMMENT)
_MODULE_OF_A_NAME = re.compile(  # ``import(/* the till's */ "./shop", { with: { type: "json" } }).Order``
    rb"(?<![\w$])import"
    + GAP
    + rb"\("
    + GAP
    + rb"(?P<module>"
    + _STRING
    + rb")(?:"
    + COMMENT
    + rb"|"
    + _STRING
    + rb"""|[^()"'/])*\)(?="""
    + GAP
    + rb"\.)"
)
_NAME, _ANY_NAME = b"$%05d", re.compile(rb"\$\d{5}")  # as long as ``import``, all of which stands on one line


def parse_ts(parser: Parser, source: bytes) -> Tree:
    """``parser.parse(source)``, or the tree of the edited source when that one has fewer errors, and names for the modules in types."""
    # Frameworks read the original syntax. Only that first tree can be shared with them.
    tree = cached_parse(parser, source)
    if tree.root_node.has_error:
        edited = _CALL_SIGNATURE.sub(rb"\1;", _EXPORT_TYPE_STAR.sub(rb"\1    ", source))
        if edited != source and _lost((again := parser.parse(edited)).root_node) < _lost(tree.root_node):
            source, tree = edited, again
    if not (loads := list(_MODULE_OF_A_NAME.finditer(source))):
        return tree
    named = parser.parse(_with_names(source, loads))
    names = _names_in_types(named, loads)
    in_types = [load for load in loads if load.start() in names]
    if in_types and len(in_types) < len(loads):  # ``import("./shop").then(open)`` loads the module
        named = parser.parse(_with_names(source, in_types))
    return named if in_types and _lost(named.root_node) <= _lost(tree.root_node) else tree


def _with_names(source: bytes, loads: list[re.Match[bytes]]) -> bytes:
    """The source with a name of its own in the place of each load."""
    taken = set(_ANY_NAME.findall(source))
    free = (name for number in itertools.count() if (name := _NAME % number) not in taken)
    parts, end = [], 0
    for load, name in zip(loads, free, strict=False):
        parts += [source[end : load.start()], name, re.sub(rb"[^\r\n]", b" ", load[0][len(name) :])]
        end = load.end()
    return b"".join([*parts, source[end:]])


def _names_in_types(tree: Tree, loads: list[re.Match[bytes]]) -> dict[int, Node]:
    """The names that stand in types for these loads, by the byte where each begins: ``$00000`` in ``x: $00000.Order`` and in
    ``x: typeof $00000.made``."""
    begin = {load.start() for load in loads}
    first = captures(_first_names_query(tree.language), tree.root_node).get("first", [])
    return {name.start_byte: name for name in first if name.start_byte in begin and _is_in_a_type(name)}


_OF_A_NAME = frozenset({"nested_identifier", "member_expression", "subscript_expression", "instantiation_expression"})


def _is_in_a_type(name: Node) -> bool:
    around = name.parent
    while around is not None and around.type in _OF_A_NAME:
        around = around.parent
    return around is not None and around.type in ("nested_type_identifier", "type_query")


@functools.cache
def _first_names_query(language: Language) -> Query:
    parts = "(nested_type_identifier module: (identifier) @first) (nested_identifier object: (identifier) @first)"
    return Query(language, f"{parts} (member_expression object: (identifier) @first)")


def modules_in_types(tree: Tree, source: bytes) -> Iterator[tuple[Node, str, int]]:
    """The names that stand in the tree for a module, each with the module as it is written, and the byte where that begins."""
    for name, load in _loads_in_types(tree, source):
        yield name, load["module"][1:-1].decode("utf-8", errors="replace"), load.start("module")


def lines_of_modules(tree: Tree, source: bytes) -> Iterator[int]:
    """The lines with code of each module that stands in a type: the tree has blanks there."""
    for name, load in _loads_in_types(tree, source):
        code = _STRING_OR_COMMENT.sub(lambda part: part[0] if part[0][:1] in (b"'", b'"') else re.sub(rb"[^\n]", b" ", part[0]), load[0])
        yield from (line for line, text in enumerate(code.split(b"\n"), start=name.start_point.row + 1) if text.strip())


def _loads_in_types(tree: Tree, source: bytes) -> Iterator[tuple[Node, re.Match[bytes]]]:
    loads = list(_MODULE_OF_A_NAME.finditer(source))
    names = _names_in_types(tree, loads) if loads else {}
    return ((names[load.start()], load) for load in loads if load.start() in names)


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
    return captures(_marked_query(tree.language), tree.root_node)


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
    return Query(language, marked_patterns())


def marked_patterns() -> str:
    calls = "(call_expression function: [" + " ".join(f"({kind})" for kind in sorted(_PREFIXED)) + "]) @call"
    assignments = "[(assignment_expression left: (_) @assigned) (augmented_assignment_expression left: (_) @assigned)]"
    names = " ".join(f'"{name.partition(".")[2]}"' for name in sorted(WRITES_FIRST_ARGUMENT))
    writers = f"((call_expression function: (member_expression property: (_) @named)) @writer (#any-of? @named {names}))"
    checks = '(binary_expression operator: "instanceof") @check'
    return f"{calls} {assignments} (for_in_statement !kind left: (_) @assigned) {writers} {checks}"
