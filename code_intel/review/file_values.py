"""What a file sets its own constants and variables to, each apart from the others on its line or in its group.

A changed value is a change for everybody who reads it, though no function changed. Which ones a file has, its symbols say, in whatever
language; Go and TypeScript are read by rules of their own, since one declaration there can hold several, or take its value from another.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from tree_sitter import Tree

from code_intel.constants import NodeKind
from code_intel.review.wording import COMMENTS, python_says, says
from pipeline.languages import go
from pipeline.languages.grammars import syntax_tree
from pipeline.languages.of_file import as_text_says
from pipeline.ts_file_walker import _TS_EXTENSIONS

#: The symbols of a file that have a value: Python has a kind of its own for a name that is not written in capitals
VALUE_KINDS = frozenset({NodeKind.CONSTANT, NodeKind.VARIABLE})


@dataclass(frozen=True)
class Value:
    code: tuple[str, ...]  # its type and what it is set to, however they are written
    shown: str  # the word that gives it to others where it is declared: ``export``, ``pub``, ``pub(crate)``
    lines: frozenset[int]  # of its declaration, but for those that hold other code, too
    made_from: frozenset[tuple[int, int, str]]  # line, column and text of each word of it that is read when the file is
    sort: tuple[str, ...] = ()  # Rust: ``const``, ``static`` or ``static mut``, which others use in different ways

    def is_told_by(self, now: Value) -> bool:
        """Whether another value is all that *now* can have changed for others: it is the same sort of thing, and at least who saw it still does."""
        return self.sort == now.sort and (self.shown in ("", now.shown) or now.shown in ("export", "pub"))


def file_values(
    path: str,
    source: bytes,
    symbols: Mapping[str, tuple[str, int]],
    apart: Collection[tuple[int, int]] = (),
    read: Callable[[], Tree | None] | None = None,
) -> dict[str, Value]:
    """By qualified name. *symbols*: the constants and variables that the graph has of the file by the same, each with its name and the line
    where it begins. *apart*: the first and the last line of each function that is told by itself, and so is no part of the value that holds it
    (``store = { limit: 5, price(n) { ... } }``). *read*: gives the file as its grammar reads it, where the caller has that. Nothing for a file
    that its grammar cannot read whole."""
    path = as_text_says(path, source)
    suffix = PurePosixPath(path).suffix
    if not symbols and suffix not in go.SPEC.extensions and suffix not in _TS_EXTENSIONS:
        return {}
    tree = read() if read is not None else syntax_tree(path, source)
    if tree is not None and tree.root_node.has_error:
        tree = None
    rows = source.split(b"\n")
    if tree is not None and suffix not in go.SPEC.extensions and suffix not in _TS_EXTENSIONS:
        return _of_symbols(tree.root_node, rows, symbols, apart, suffix in (".py", ".pyi"))
    found: list[tuple[str, Any, tuple[str, ...], bool, list[Any]]] = []
    other: set[int] = set()
    for node in tree.root_node.named_children if tree is not None else ():
        if node.type in COMMENTS:
            continue
        here = list((_in_go if suffix in go.SPEC.extensions else _in_ts)(node, apart))
        found += [one for one in here if one[0]]
        for part in [one[1] for one in here if not one[0]] if here else [node]:
            other |= _lines(part)
    return {
        name: Value(
            code,
            "export" if is_exported else "",
            frozenset(_lines(declared) - other),
            frozenset(word for part in read for word in _words(part, rows)),
        )
        for name, declared, code, is_exported, read in found
    }


def _of_symbols(
    root: Any, rows: list[bytes], symbols: Mapping[str, tuple[str, int]], apart: Collection[tuple[int, int]], is_python: bool
) -> dict[str, Value]:
    """Each symbol by the declaration of its name that begins on its line: Python's ``LIMIT: int = 5``, Rust's ``const LIMIT: u32 = 5;``."""
    at: dict[int, dict[str, str]] = {}
    for qualified, (name, line) in symbols.items():
        at.setdefault(line, {})[name] = qualified
    lines, found = sorted(at), dict[str, Any]()
    todo = [root]
    while todo:
        node = todo.pop()
        first, last = node.start_point[0] + 1, node.end_point[0] + 1
        named = node.child_by_field_name("name") or node.child_by_field_name("left")
        # the variable of a loop is no constant, and the lines of its body are not its declaration
        said = at.get(first, {}).get(_text(named)) if named is not None and node.type != "for_statement" else None
        if said is not None and said not in found:
            found[said] = node
            if (more := node.child_by_field_name("right")) is not None and more.type == "assignment":  # Python: ``DEBUG = TESTING = False``
                todo.append(more)
        elif (i := bisect_left(lines, first)) < len(lines) and lines[i] <= last:  # one of them begins in it
            todo.extend(reversed(node.children))
    out, ids = {}, {node.id for node in found.values()}
    for qualified, node in found.items():
        if node.type == "const_item" and _text(node.child_by_field_name("name")) == "_":
            continue  # Rust: nobody can read it, and what stands in it is code: ``const _: () = { impl Go for Bar { ... } };``
        whole, value = node, node.child_by_field_name("value") or node.child_by_field_name("right")
        while whole.parent is not None and whole.parent.type == "assignment":
            whole = whole.parent
        set_with_it = [whole]
        while (more := set_with_it[-1].child_by_field_name("right")) is not None and more.type == "assignment":
            set_with_it.append(more)
        while value is not None and value.type == "assignment":
            value = value.child_by_field_name("right")
        is_all = all(one.id in ids for one in set_with_it) and not _sets_another(value)
        kind = node.child_by_field_name("type")
        if is_python:
            code = tuple(word for part in (kind, value) for word in (python_says(part) if part is not None else ("",)))
        else:
            code = _said(apart, kind, value)
        shown = next(("".join(_text(n).split()) for n in node.children if n.type == "visibility_modifier"), "")
        sort = (node.type, *(_text(n) for n in node.children if n.type == "mutable_specifier"))
        # ``DEBUG = app.debug = False``: what no name of the graph stands for there changes with it, and its line does not tell that
        lines_of = frozenset(_lines(whole) - _beside(whole, found.values())) if is_all else frozenset[int]()
        out[qualified] = Value(code, shown, lines_of, frozenset(_words(value, rows)), sort)
    return out


def _beside(node: Any, others: Collection[Any]) -> set[int]:
    """The lines of a declaration that hold other code, too, which is none of these *others*."""
    lines, out, at = _lines(node), set(), node
    while at is not None:
        for step in ("prev_named_sibling", "next_named_sibling"):
            near = getattr(at, step)
            while near is not None and (shared := _lines(near) & lines):
                if near.type not in COMMENTS and not any(near.start_byte <= n.start_byte and n.end_byte <= near.end_byte for n in others):
                    out |= shared
                near = getattr(near, step)
        at = at.parent
    return out


def _sets_another(value: Any) -> bool:
    """``BASE = (hi := 0)``: who reads ``hi`` is told by no line of ``BASE``. A function in it runs later."""
    todo = [value] if value is not None else []
    while todo:
        node = todo.pop()
        if node.type == "named_expression":
            return True
        if not _is_function(node) or _is_called(node):
            todo.extend(node.children)
    return False


def _in_ts(statement: Any, apart: Collection[tuple[int, int]]) -> Iterator[tuple[str, Any, tuple[str, ...], bool, list[Any]]]:
    """(name, the node that declares it, what that says, whether it is exported, the parts whose words are read) of each. Without a name what
    takes a value apart, ``{ b } = conf``."""
    is_exported = statement.type == "export_statement"
    declaration = statement.child_by_field_name("declaration") if is_exported else statement
    if declaration is None or declaration.type not in ("lexical_declaration", "variable_declaration"):
        return
    for one in declaration.named_children:
        name, value = one.child_by_field_name("name"), one.child_by_field_name("value")
        if one.type == "variable_declarator" and name.type == "identifier":
            yield _text(name), one, _said(apart, one.child_by_field_name("type"), value), is_exported, [value]
        elif one.type not in COMMENTS:
            yield "", one, (), False, []


def _in_go(declaration: Any, apart: Collection[tuple[int, int]]) -> Iterator[tuple[str, Any, tuple[str, ...], bool, list[Any]]]:
    """A constant without a value takes the type and the value of the one above it, and ``iota`` is its place in the group
    (https://go.dev/ref/spec#Constant_declarations). Nobody can read ``_``, which is given back without a name."""
    if declaration.type not in ("const_declaration", "var_declaration"):
        return
    specs = [n for one in declaration.named_children for n in (one.named_children if one.type == "var_spec_list" else [one])]
    given = None
    for place, spec in enumerate(n for n in specs if n.type in ("const_spec", "var_spec")):
        if given is None or spec.type == "var_spec" or spec.child_by_field_name("value") is not None:
            given = spec
        kind, value = given.child_by_field_name("type"), given.child_by_field_name("value")
        names = [n for n in spec.children_by_field_name("name") if n.type == "identifier"]
        values = [n for n in value.named_children if n.type not in COMMENTS] if value is not None else []
        for n, name in enumerate(names):
            own = values[n] if len(values) == len(names) else value
            code = (spec.type, *_said(apart, kind, own))  # a ``const`` is not set, and has no type of its own
            called = _text(name) if _text(name) != "_" else ""
            yield called, spec, (*code, str(place)) if "iota" in code else code, False, [kind, own]


def _words(part: Any, rows: list[bytes]) -> Iterator[tuple[int, int, str]]:
    """Not those in a function, which runs later, but for one that is called right there. The column is in characters, as the graph has it."""
    todo = [part] if part is not None else []
    while todo:
        node = todo.pop()
        if _is_function(node) and not _is_called(node):
            continue
        if not node.children:
            row, column = node.start_point
            yield row + 1, len(rows[row][:column].decode("utf-8", "replace")), _text(node)
        todo.extend(node.children)


def _is_function(node: Any) -> bool:
    """Python's ``lambda: 1`` has no part for the parameters that it does not take."""
    has_parameters = any(node.child_by_field_name(name) is not None for name in ("parameters", "parameter"))
    return node.child_by_field_name("body") is not None and (has_parameters or node.type == "lambda")


def _is_called(function: Any) -> bool:
    inner, around = function, function.parent
    while around is not None and around.type == "parenthesized_expression":
        inner, around = around, around.parent
    return around is not None and around.child_by_field_name("function") == inner


def _said(apart: Collection[tuple[int, int]], *parts: Any) -> tuple[str, ...]:
    return tuple(word for part in parts for word in (says(part, _functions(part, apart)) if part is not None else ("",)))


def _functions(part: Any, apart: Collection[tuple[int, int]]) -> set[int]:
    """The ids of the functions in it that begin and end on such lines."""
    out, todo = set[int](), [part] if apart else []
    while todo:
        node = todo.pop()
        held = node.child_by_field_name("value")  # ``price: (n) => ...``: the symbol begins where its key does
        function = node if _is_function(node) else held if held is not None and _is_function(held) else None
        if function is not None and (node.start_point[0] + 1, node.end_point[0] + 1) in apart:
            out.add(function.id)
        else:
            todo.extend(node.children)
    return out


def _lines(node: Any) -> set[int]:
    """C: a preprocessor line ends before the first sign of the next one, which is not its own."""
    first, (last, column) = node.start_point[0], node.end_point
    return set(range(first + 1, last + (2 if column or last == first else 1)))


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", "replace")
