"""Parse Go, with what tree-sitter-go 0.25.0 does not know yet."""

from __future__ import annotations

import re
from collections.abc import Generator, Iterator
from typing import TYPE_CHECKING, TypeAlias, TypeVar

from pipeline.languages.engine import Grammar, text
from pipeline.languages.go_types import type_param_nodes

if TYPE_CHECKING:
    from tree_sitter import Node, Tree

_TOKEN = re.compile(  # Go spec, "Comments", "Rune literals" and "String literals": what stands in one is no code
    rb"""//[^\n]*|/\*.*?\*/|`[^`]*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])+'|\bnew(?=\s*\()|[()]""", re.S
)


_Answer = TypeVar("_Answer")
# a function that asks others like it, or itself, by `yield` and goes on with their answer
Asking: TypeAlias = Generator["Asking[_Answer]", _Answer, _Answer]


def settled(asking: Asking[_Answer]) -> _Answer:
    """The answer of such a function. Its questions wait in a list and not on Python's stack, so an expression may be as deep as it
    likes: generated code writes a text as a sum of thousands of lines, and each `+` holds the ones before it."""
    waiting: list[Asking[_Answer]] = []
    given: list[_Answer] = []  # the answer to the last question, until it is handed on
    question: Asking[_Answer] | None = asking
    while True:
        try:
            if question is None:
                question = waiting[-1].send(given.pop())
            else:
                waiting.append(question)
                question = next(question)
        except StopIteration as done:
            waiting.pop()
            question = None
            given.append(done.value)
            if not waiting:
                return given.pop()


def parse_go(grammar: Grammar, source: bytes) -> Tree:
    """The syntax tree of a file or a part of one. ``new`` takes any expression since Go 1.26 (Go spec, "Allocation"),
    but the grammar reads only a type there: a call it cannot read is read as one of a function with a name as long, so
    the tree's positions are those of ``source``."""
    tree = grammar.parse(source)
    if not tree.root_node.has_error:
        return tree
    read = source
    for start, end in _calls_of_new(source):
        call = read[start:end]
        as_function = b"neu" + call[3:]
        if _fails(grammar, call) and not _fails(grammar, as_function):
            read = read[:start] + as_function + read[end:]
    return tree if read == source else grammar.parse(read)


_BODY = re.compile(rb"^((?:func\b|\))[^\n]*\{)\n.*?^\}", re.S | re.M)  # of a function, as gofmt sets it: `)` ends a long signature
_NUMBERS = re.compile(rb"^const \(\n(?:[ \t]*(?://[^\n]*|\w+[ \t]*=[ \t]*(?:[-+]?\d[\w.]*|\"[^\"\n]*\"))?\n)+\)", re.M)


def declarations(grammar: Grammar, source: bytes) -> bytes:
    """A file without what says nothing about types: the bodies of its functions, and lists of constants that are numbers
    or strings. The whole file where the rest cannot be read."""
    short = _NUMBERS.sub(b"", _BODY.sub(rb"\1}", source))
    return source if grammar.parse(short).root_node.has_error else short


def imports_of(root: Node, source: bytes) -> list[tuple[str, str]]:
    """What a file imports: the name that is written before the path, "" for none, and the path."""
    out = []
    for decl in root.named_children:
        if decl.type == "import_declaration":
            for spec in (s for c in decl.named_children for s in (c.named_children if c.type == "import_spec_list" else [c])):
                if spec.type == "import_spec":
                    name = spec.child_by_field_name("name")
                    out.append((text(name, source) if name is not None else "", text(part(spec, "path"), source).strip('"`')))
    return out


#: What holds the names that are declared in it (Go spec, "Blocks").
_BLOCKS = frozenset(
    "function_declaration method_declaration func_literal block if_statement for_statement expression_switch_statement type_switch_statement "
    "select_statement expression_case type_case default_case communication_case type_spec type_alias".split()
)
#: What declares names for the code after it, and its field that holds them (Go spec, "Declarations and scope").
_DECLARING = {
    "var_spec": "name",
    "const_spec": "name",
    "short_var_declaration": "left",
    "range_clause": "left",
    "receive_statement": "left",
}
_FUNCTIONS = ("function_declaration", "method_declaration", "func_literal")


def in_scope(root: Node, source: bytes) -> Iterator[tuple[Node, list[dict[str, Node]]]]:
    """Each node of a file in the order of the text, with the names that are declared where it stands, each with the node that
    declares it: of the file first, the innermost block last. The lists change as the walk goes on."""
    blocks: list[dict[str, Node]] = [{}]
    todo: list[Node | list[Node] | None] = [root]  # names: declared from here on; None: the end of a block
    while todo:
        node = todo.pop()
        if node is None:
            blocks.pop()
        elif isinstance(node, list):
            blocks[-1].update((text(name, source), name) for name in node)
        else:
            yield node, blocks
            if node.type in ("type_spec", "type_alias"):  # the type sees its own name
                blocks[-1][text(part(node, "name"), source)] = part(node, "name")
            if node.type in _BLOCKS:
                blocks.append({text(name, source): name for name, _constraint in type_param_nodes(node)})
                todo.append(None)
            todo += reversed(_in_order(node))


def not_declared(root: Node, source: bytes) -> set[str]:
    """The names with which a file selects something exported, as with the name of a package, where no block around the
    place declares them: each is imported, or declared in the package, or the language's own."""
    out: set[str] = set()
    for node, blocks in in_scope(root, source):
        if node.type in ("selector_expression", "qualified_type"):
            before, name = (part(node, f) for f in (("operand", "field") if node.type == "selector_expression" else ("package", "name")))
            if before.type in ("identifier", "package_identifier") and text(name, source)[:1].isupper():
                out |= {text(before, source)}.difference(*blocks)
    return out


def _in_order(node: Node) -> list[Node | list[Node] | None]:
    """The parts of a node, with the names that it declares where they begin to count."""
    parts: list[Node | list[Node] | None] = [*node.named_children]
    if node.type in _DECLARING:
        return [*parts, _names_in(node, _DECLARING[node.type])]
    if node.type in _FUNCTIONS and (body := node.child_by_field_name("body")) is not None:  # what it takes and gives counts in there only
        lists = [found for f in ("receiver", "parameters", "result") if (found := node.child_by_field_name(f)) is not None]
        return [
            *(n for n in parts if n != body),
            [name for found in lists for each in found.named_children for name in _names_in(each, "name")],
            body,
        ]
    if node.type in ("type_case", "default_case") and node.parent is not None and node.parent.type == "type_switch_statement":
        types = node.children_by_field_name("type")  # `switch opts := x.(type)`: declared in each case, after its types
        return [*types, _names_in(node.parent, "alias"), *(n for n in parts if n not in types)]
    if node.type == "type_switch_statement":
        names = node.children_by_field_name("alias")
        return [n for n in parts if n not in names]
    return parts


def _names_in(node: Node, field: str) -> list[Node]:
    """The names in a field that holds one, or several in a list."""
    found = node.children_by_field_name(field)
    return [n for each in found for n in (each.named_children if each.type == "expression_list" else [each]) if n.type == "identifier"]


def top_level(root: Node, source: bytes, *, types_only: bool = False) -> set[str]:
    """The names a file declares at package level."""
    out: set[str] = set()
    for decl in root.named_children:
        if decl.type == "type_declaration" or (not types_only and decl.type in ("var_declaration", "const_declaration")):
            specs = [s for c in decl.named_children for s in (c.named_children if c.type == "var_spec_list" else [c])]
            out.update(text(name, source) for spec in specs for name in spec.children_by_field_name("name"))
        elif decl.type == "function_declaration" and not types_only:
            out.add(text(part(decl, "name"), source))
    return out


def _calls_of_new(source: bytes) -> Iterator[tuple[int, int]]:
    """Where each `new(...)` starts and ends, one inside another first."""
    start: int | None = None
    opened: list[int | None] = []  # for each parenthesis that is open, where the `new` before it starts
    for m in _TOKEN.finditer(source):
        if m[0] == b"new":
            start = m.start()
        elif m[0] == b"(":
            opened.append(start)
            start = None
        elif m[0] == b")" and opened and (called := opened.pop()) is not None:
            yield called, m.end()


def _fails(grammar: Grammar, expression: bytes) -> bool:
    return grammar.parse(b"package p\nvar _ = " + expression).root_node.has_error


def part(node: Node, name: str) -> Node:
    """The field of a node that the grammar gives each of its kind."""
    found = node.child_by_field_name(name)
    assert found is not None, f"{node.type} without {name}"
    return found


def instantiated(call: Node) -> Node | None:
    """The type that a call with type arguments is read to convert to. `*f[T](x)` is read as a conversion to a pointer,
    but that one has parentheses (Go spec, "Conversions"): it takes what the call returns."""
    written = call.child_by_field_name("type")
    while written is not None and written.type == "pointer_type":
        written = written.named_children[0]
    return written
