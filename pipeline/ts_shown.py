"""What a TypeScript or JavaScript file shows to the files that import it.

When a file changes, those that import it have to be read again only if it shows them something else now. What it shows is its text,
layout and comments included, without the function bodies that nobody outside looks into (:func:`_hidden`). They are most of the code
and most of the edits. An importer learns what a call gives from the written return type, and looks into the body only where that is
missing and the function returns something with a type (:func:`shows_its_body`), or where the body gives a variable of the file, or a
field of its class, a value, or puts one into a list of the file. Then it is what leads there that shows (:func:`_kept`), and no other
statement of the body.

**Nothing may read more of a file on behalf of another one.** ``test_the_tracer_sees_no_more_of_another_file_than_it_shows`` holds the
call tracer to it: with every other file :func:`masked` it has to find the same links.
"""

from __future__ import annotations

import bisect
import functools
import hashlib
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import NamedTuple

from tree_sitter import Language, Node, Query, QueryCursor, Tree

from pipeline.languages.ts_builtins import ARRAY_ADDS, WRITES_FIRST_ARGUMENT
from pipeline.ts_scopes import CLASSES, FUNCTIONS

_WORD = re.compile(r"[^\W\d][\w$]*|\$[\w$]*")
_WRITERS = frozenset(name.rpartition(".")[2].encode() for name in (*ARRAY_ADDS, *WRITES_FIRST_ARGUMENT))
_ANY_CALL = 0
_MAY_CALL = re.compile(rb"[(`]|\b(?:await|new|yield)\b")
_WITHOUT_A_TYPE = frozenset(
    {"string", "template_string", "number", "regex", "true", "false", "null", "undefined", "unary_expression", "update_expression"}
    | {"jsx_element", "jsx_fragment", "jsx_self_closing_element"}
)  # that names a class or a function of the project
_NAMED = FUNCTIONS | CLASSES | {"interface_declaration", "type_alias_declaration", "enum_declaration", "function_signature"}
_VARIABLES = frozenset({"lexical_declaration", "variable_declaration"})


def returned_by(function: Node) -> list[Node]:
    """The expressions that a function returns, without those of the functions and classes in it."""
    body = function.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return [body] if body is not None else []
    found, stack = [], [body]
    while stack:
        for child in stack.pop().named_children:
            if child.type == "return_statement":
                found += [r for r in child.named_children if r.type != "comment"][:1]
            elif child.type not in FUNCTIONS and child.type not in CLASSES:
                stack.append(child)
    return found


def shows_its_body(function: Node) -> bool:
    """Whether its callers learn from a function's body what they get: it has no written return type, and it returns something that can have
    one, ``new Cart()``, ``load()`` or an object whose members are functions of the body. A text, a number and markup have none."""
    return function.child_by_field_name("return_type") is None and any(map(_may_have_a_type, returned_by(function)))


def _may_have_a_type(value: Node | None) -> bool:
    if value is None or value.type in _WITHOUT_A_TYPE or value.text == b"undefined":
        return False
    if value.type in ("parenthesized_expression", "non_null_expression", "await_expression"):
        return any(_may_have_a_type(c) for c in value.named_children if c.type != "comment")
    if value.type == "ternary_expression":
        return any(_may_have_a_type(value.child_by_field_name(end)) for end in ("consequence", "alternative"))
    if value.type == "binary_expression":
        chooses = any(c.type in ("??", "||", "&&") for c in value.children)
        return chooses and any(_may_have_a_type(value.child_by_field_name(side)) for side in ("left", "right"))
    return True


@dataclass(frozen=True)
class _Statement:
    """One statement of a file, as others see it."""

    names: tuple[str, ...]  # that it declares; none where it does something else, too
    offers: bool  # them to other files, maybe; what it imports is for this file
    text: bytes

    def __str__(self) -> str:
        return hashlib.blake2b(self.text, digest_size=6).hexdigest()


def digest(tree: Tree, source: bytes) -> str:
    """What :func:`new_names` compares a later text of the file with. "" for a file with a syntax error, which shows all of itself."""
    if tree.root_node.has_error:
        return ""
    return " ".join([_kind(tree.root_node), *map(str, _statements(tree, source))])


def new_names(before: str, tree: Tree, source: bytes) -> frozenset[str] | None:
    """The names that a file may offer to others beside all that it showed when its digest was *before*. None where it shows
    something else now: whoever imports it has to be read again."""
    if not before or tree.root_node.has_error:
        return None
    kind, *old = before.split(" ")
    if kind != _kind(tree.root_node):
        return None
    new: list[_Statement] = []
    kept: list[bytes] = []
    for statement in _statements(tree, source):
        if len(kept) < len(old) and str(statement) == old[len(kept)]:
            kept.append(statement.text)
        else:
            new.append(statement)
    if len(kept) < len(old) or any(not statement.names for statement in new):
        return None
    there = b"".join(kept)
    if any(says(there, name) for statement in new for name in statement.names):  # what stayed may mean the new one now
        return None
    return frozenset(name for statement in new if statement.offers for name in statement.names)


def words(text: str) -> frozenset[str]:
    return frozenset(_WORD.findall(text))


def says(text: bytes, name: str) -> bool:
    """Whether a text has this name as a word."""
    return re.search(rb"(?<![\w$])" + re.escape(name.encode()) + rb"(?![\w$])", text) is not None


def masked(tree: Tree, source: bytes) -> bytes:
    """The text of a file with nothing in the bodies that it does not show, nor in the comments between its statements. Every other
    character keeps its place."""
    text = bytearray(source)
    between = [(node.start_byte, node.end_byte) for node in tree.root_node.named_children if node.type == "comment"]
    for start, end in [*((start, end) for start, end, _ in _hidden(tree)), *between]:
        text[start:end] = re.sub(rb"[^\n]", b" ", source[start:end])
    return bytes(text)


def _kind(root: Node) -> str:
    """A first import or export makes a script a module, whose other names are its own."""
    return "".join(sorted({c.type[0] for c in root.named_children if c.type in ("import_statement", "export_statement")})) or "-"


def _statements(tree: Tree, source: bytes) -> list[_Statement]:
    """The statements of a file, without the comments between them. What stands on one line with what is kept, for by its line and
    column a function in it is known."""
    hidden = _hidden(tree)
    found, at, end = [], 0, 0
    for node in tree.root_node.named_children:
        if node.type == "comment":
            continue
        start, behind, end = node.start_byte, end, node.end_byte
        pieces = [b"" if behind and b"\n" not in source[behind:start] else b"\n"]
        while at < len(hidden) and hidden[at][0] < end:
            pieces += [source[start : hidden[at][0]], hidden[at][2]]
            start = hidden[at][1]
            at += 1
        found.append(_Statement(_names(node), node.type != "import_statement", b"".join((*pieces, source[start:end]))))
    return found


def _hidden(tree: Tree) -> list[tuple[int, int, bytes]]:
    """Where that stands in the bodies which nobody outside looks into, in the order of the file, none inside another, and what a digest
    has in its place: all of a body, or of one that shows something the statements that do not lead there (:func:`_kept`)."""
    functions, writes, built = _functions_and_writes(tree)
    places, whole = [write.at for write in writes], [(value.start_byte, value.end_byte) for value in _made_at_once(tree.root_node)]
    values = [start for start, _ in whole]  # none of them in another
    writers: dict[str, set[int]] = {}  # name -> who gives it another value or member (:class:`_Write`)
    for write in writes:
        if write.by is not None:
            for name in write.names:
                writers.setdefault(name, set()).add(write.by)
    hidden: list[tuple[int, int, bytes]] = []
    around_it = 0  # where the functions end that began before
    for function in functions:
        is_inside, around_it = function.start_byte < around_it, max(around_it, function.end_byte)
        body = function.child_by_field_name("body")
        if body is None or body.type != "statement_block":
            continue
        start, end = body.start_byte, body.end_byte
        around, value = bisect.bisect(hidden, (start, end, b"")), bisect.bisect(values, start)
        if (around and start < hidden[around - 1][1]) or (value and end <= whole[value - 1][1]):
            continue
        name = function.child_by_field_name("name")
        if name is not None and name.text == b"constructor":  # it gives the fields
            continue
        inside = writes[bisect.bisect(places, start) : bisect.bisect_left(places, end)]
        gives = [r.start_byte for r in returned_by(function)] if shows_its_body(function) else []
        # one in another function may give a value to a name of that one, which returns it
        gives += [write.at for write in inside if write.outside or (is_inside and write.names)]
        gives += built[bisect.bisect(built, start) : bisect.bisect_left(built, end)]
        if not gives:
            bisect.insort(hidden, (start + 1, end - 1, b"\n" if body.start_point.row < body.end_point.row else b""))
            continue
        kept, behind = _kept(function, body, gives, inside, writers), start + 1
        for part in body.named_children:
            if part.id not in kept:  # with the space before it, so that a line more is a line less again
                bisect.insort(hidden, (behind, part.end_byte, b""))
            behind = part.end_byte
    return hidden


def _kept(function: Node, body: Node, gives: list[int], writes: list[_Write], writers: Mapping[str, set[int]]) -> set[int]:
    """The statements of a body that others can learn from: those in which one of the places stands where it *gives* something, a returned
    value or one that is written outside, and what gives a value to a name that one of these says, to the end. Of the *writes* in the body
    many stand further inside, in a callback or a function of it. Where not this run alone writes to such a name, any call may do it
    (:mod:`pipeline.ts_flow`)."""
    parts = [part for part in body.named_children if part.type != "comment"]
    starts = [part.start_byte for part in parts]
    giving: dict[str, list[int]] = {}  # name -> the statements that can give it a value or a member
    for at, part in enumerate(parts):
        for name in _bound_by(part):
            giving.setdefault(name, []).append(at)
    for write in writes:
        for name in write.names:
            giving.setdefault(name, []).append(bisect.bisect(starts, write.at) - 1)
    todo, kept, needed, by_calls = [bisect.bisect(starts, at) - 1 for at in gives], set[int](), set[str](), False
    while todo:
        if (at := todo.pop()) in kept:
            continue
        kept.add(at)
        new = words(_text(parts[at])) - needed
        needed |= new
        for name in new:
            todo += giving.get(name, ())
            by = writers.get(name, ())
            if not by_calls and by and (len(by) > 1 or function.id not in by):
                by_calls = True
                todo += [i for i, part in enumerate(parts) if _MAY_CALL.search(part.text or b"")]
    return {parts[at].id for at in kept}


def _bound_by(statement: Node) -> frozenset[str]:
    """The names that a statement of a body can give a value or a member to. Of ``if``, ``for`` and all else that has parts of its own every
    word: what it asks can say what a name is behind it."""
    inner = next((c for c in statement.named_children if c.type != "comment"), None) if statement.type == "expression_statement" else None
    if inner is not None and inner.type == "await_expression":
        inner = next((c for c in inner.named_children if c.type != "comment"), None)
    if inner is not None and inner.type == "call_expression":
        called, given = inner.child_by_field_name("function"), inner.child_by_field_name("arguments")
        name = called.child_by_field_name("property") if called is not None else None
        writes = name is None or name.text in _WRITERS
        return words(" ".join(_text(part) for part in (called, given if writes and name is not None else None) if part is not None))
    if statement.type in _VARIABLES:
        parts = [part.child_by_field_name("name") for part in statement.named_children if part.type == "variable_declarator"]
        return frozenset(name for part in parts if part is not None for name in _identifiers(part))
    own = statement.child_by_field_name("name") if statement.type in _NAMED else None
    return words(_text(own or statement))


class _Write(NamedTuple):
    """Where something gets another value or member."""

    at: int
    names: frozenset[str]  # in what is written to
    outside: bool  # others can see it
    by: (
        int | None
    )  # the function that does it to a name of its own, ``_ANY_CALL`` for one that another run can do, or None where the file does


def _functions_and_writes(tree: Tree) -> tuple[list[Node], list[_Write], list[int]]:
    """The functions of a file, what is written in it, and where a class says what it is built on, each in its order. ``walks(Animal)`` can
    give the class back that a body builds on it: that counts as what the body gives."""
    parts, own = QueryCursor(_query(tree.language)).captures(tree.root_node), _own_names(tree.root_node)
    functions, handed = sorted(parts.get("function", ()), key=lambda node: (node.start_byte, -node.end_byte)), parts.get("handed", ())
    written = [*parts.get("written", ()), *(node for node in handed if _is_written_to(node)), *filter(None, map(_list_filled_by, handed))]
    writes, around, begun = list[_Write](), list[Node](), 0
    for node in sorted(written, key=lambda node: node.start_byte):
        at, names = node.start_byte, frozenset(_identifiers(node))
        while begun < len(functions) and functions[begun].start_byte <= at:
            around.append(functions[begun])
            begun += 1
        while around and around[-1].end_byte <= at:
            around.pop()
        outside = not own.isdisjoint(names) or _gives_a_field(node)
        by = None if not around else _ANY_CALL if outside or len(around) > 1 else around[-1].id
        writes.append(_Write(at, names, outside, by))
    return functions, writes, sorted(node.start_byte for node in parts.get("built", ()))


def _list_filled_by(handed: Node) -> Node | None:
    """The list that the call to which this is the first argument puts something into: ``shops`` of ``shops.push(new Shop())``."""
    call = handed.parent.parent if handed.parent is not None else None
    called = call.child_by_field_name("function") if call is not None else None
    name = called.child_by_field_name("property") if called is not None else None
    return called.child_by_field_name("object") if called is not None and name is not None and _text(name) in ARRAY_ADDS else None


def _is_written_to(handed: Node) -> bool:
    """Whether the call to which this is the first argument writes to it: ``Object.assign(x, y)``."""
    call = handed.parent.parent if handed.parent is not None else None
    called = call.child_by_field_name("function") if call is not None else None
    holder, name = (called.child_by_field_name(part) if called is not None else None for part in ("object", "property"))
    if holder is not None and holder.type == "member_expression":  # ``globalThis.Object``
        holder = holder.child_by_field_name("property")
    return holder is not None and name is not None and f"{_text(holder)}.{_text(name)}" in WRITES_FIRST_ARGUMENT


def _gives_a_field(target: Node) -> bool:
    """Whether what is written to is a field of the class around, ``this.held = made``, and no type is written with the field: then the
    value says what it holds."""
    around: Node | None = target
    while around is not None and around.type != "class_body":
        around = around.parent
    if around is None:
        return False
    parts = [target]
    while parts:
        part = parts.pop()
        holder = part.child_by_field_name("object")
        if holder is None:  # ``[this.a, this.b] = both``, ``(this.a as Cart) = made``
            parts += part.named_children
        elif holder.type == "this":
            name = part.child_by_field_name("property")
            if name is None or _text(name) not in _typed_fields(around):
                return True
    return False


def _typed_fields(body: Node) -> set[str]:
    """The fields of a class that have a written type, those among the parameters of its constructor too."""
    found = set()
    for member in body.named_children:
        parameters = member.child_by_field_name("parameters") if member.type == "method_definition" else None
        for field in parameters.named_children if parameters is not None else [member]:
            name = field.child_by_field_name("pattern") or field.child_by_field_name("name")
            if name is not None and field.child_by_field_name("type") is not None:
                if parameters is None or any(c.type in ("accessibility_modifier", "readonly", "override_modifier") for c in field.children):
                    found.add(_text(name))
    return found


def _made_at_once(root: Node) -> Iterator[Node]:
    """The values that are made when the file loads: who reads one depends on every call in it, callbacks included."""
    for node in root.named_children:
        inside = node.child_by_field_name("declaration") or node if node.type == "export_statement" else node
        for part in inside.named_children if inside.type in _VARIABLES else ():
            value = part.child_by_field_name("value")
            if value is not None and value.type not in FUNCTIONS:
                yield value


def _own_names(root: Node) -> set[str]:
    """The names that a file declares outside of its functions and classes, in any block, and those of its exports in CommonJS."""
    found, stack = {"module", "exports"}, [root]
    while stack:
        for child in stack.pop().named_children:
            if child.type == "variable_declarator" and (name := child.child_by_field_name("name")) is not None:
                found.update(_identifiers(name))
            elif child.type in _NAMED:
                found.update(_names(child))
            if child.type not in FUNCTIONS and child.type not in CLASSES:
                stack.append(child)
    return found


def _names(node: Node) -> tuple[str, ...]:
    """The names that a statement declares, or none where it does something else, too."""
    if node.type == "import_statement":
        return tuple(_imported(node))
    if node.type == "export_statement":
        inside = node.child_by_field_name("declaration")
        return _names(inside) if inside is not None and not any(c.type == "default" for c in node.children) else ()
    if node.type in _VARIABLES:
        parts = [part.child_by_field_name("name") for part in node.named_children if part.type == "variable_declarator"]
        plain = [_text(name) for name in parts if name is not None and name.type == "identifier"]
        return tuple(plain) if len(plain) == len(parts) else ()
    name = node.child_by_field_name("name") if node.type in _NAMED else None
    return (_text(name),) if name is not None else ()


def _imported(node: Node) -> Iterator[str]:
    clause = next((c for c in node.named_children if c.type == "import_clause"), None)
    for part in clause.named_children if clause is not None else ():
        if part.type != "named_imports":  # ``import all, * as shop``
            yield from _identifiers(part)
        for each in part.named_children if part.type == "named_imports" else ():
            name = each.child_by_field_name("alias") or each.child_by_field_name("name")
            if name is not None:
                yield _text(name)


def _identifiers(node: Node) -> Iterator[str]:
    stack = [node]
    while stack:
        each = stack.pop()
        if each.type in ("identifier", "shorthand_property_identifier_pattern"):
            yield _text(each)
        stack += each.named_children


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", "replace")


@functools.cache
def _query(language: Language) -> Query:
    """Every function, what is given another value or another member (``x = 1``, ``x.a ??= 1``, ``[x] = y``, ``x++``, ``delete x.a``,
    ``for (x of y)``), and what is handed to a method as its first argument."""
    functions = " ".join(f"({kind}) @function" for kind in sorted(FUNCTIONS))
    return Query(
        language,
        f"""{functions}
        (assignment_expression left: (_) @written) (augmented_assignment_expression left: (_) @written)
        (update_expression argument: (_) @written) (unary_expression operator: "delete" argument: (_) @written)
        (for_in_statement !kind left: (_) @written) (class_heritage) @built
        (call_expression function: (member_expression) arguments: (arguments . (_) @handed))""",
    )
