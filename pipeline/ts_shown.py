"""What a TypeScript or JavaScript file shows to the files that import it, by name.

When a file changes, those that import it have to be read again only if they can see what changed. What a file shows is its text,
layout and comments included, without the function bodies that nobody outside looks into (:func:`_hidden`). They are most of the code
and most of the edits. An importer learns what a call gives from the written return type, and looks into the body only where that is
missing and the function returns something with a type (:func:`shows_its_body`), or where the body gives a variable of the file, or a
field of its class, a value, or puts one into a list of the file. Then it is what leads there that shows (:func:`_kept`), and no other
statement of the body.

**Every look for something in another file begins at a name in a text**, and leads to the next name that is written there. So a file is
compared statement by statement, and who says none of the names that a changed statement goes by, nor one whose own statement says one,
and so on through the files in between (:func:`readers`), sees nothing of the change. Only a default export has no name of its own: it
is followed by what each import calls it. What no import brings (``export *``, ``declare global``) counts for whoever imports the file
(:data:`EVERYBODY`).

**Nothing may read more of a file on behalf of another one.** ``test_the_tracer_sees_no_more_of_another_file_than_it_shows`` holds the
call tracer to it: with every other file :func:`masked` it has to find the same links.
``test_who_is_not_led_to_a_statement_by_a_name_has_the_same_links_without_it`` holds it to the names.
"""

from __future__ import annotations

import bisect
import functools
import hashlib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, replace
from typing import NamedTuple

from tree_sitter import Language, Node, Query, QueryCursor, Tree

from pipeline.languages.ts_builtins import ARRAY_ADDS, WRITES_FIRST_ARGUMENT
from pipeline.shown import came_or_went
from pipeline.ts_recover import GAP
from pipeline.ts_scopes import CLASSES, FUNCTIONS, parameters

#: Stands for whoever imports the file, directly or through others.
EVERYBODY = "*"
#: What a file exports as its default, or as a whole (``module.exports = ``): each importer calls it as it likes.
DEFAULT = "default"
_ALL = frozenset({EVERYBODY})
#: Before a name in a digest that the file does not offer to others.
_OWN = "."
WRAPPERS = frozenset({"memo", "forwardRef"})  # of a component
_COMMONJS = frozenset({"module", "exports"})
_WORD = re.compile(r"[^\W\d][\w$]*|\$[\w$]*")
_LOADS = re.compile(rb"\b(?:require|import)" + GAP + rb"\(" + GAP + rb"['\"`]([^'\"`]+)['\"`]")  # ``import(/* the till's */ "./shop")``
_CASTS = frozenset({"as_expression", "satisfies_expression", "type_assertion", "non_null_expression"})
_IMPORTS = re.compile(rb"\bimport" + GAP + rb"\(")
_PARTS = frozenset(
    {"identifier", "member_expression", "object", "ternary_expression", "await_expression", "parenthesized_expression", *_CASTS}
)
_NAMED = (
    FUNCTIONS | CLASSES | {"interface_declaration", "type_alias_declaration", "enum_declaration", "function_signature", "internal_module"}
)
_WRITERS = frozenset(name.rpartition(".")[2].encode() for name in (*ARRAY_ADDS, *WRITES_FIRST_ARGUMENT))
_ANY_CALL = 0
_MAY_CALL = re.compile(rb"[(`]|\b(?:await|new|yield)\b")
_WITHOUT_A_TYPE = frozenset(
    {"string", "template_string", "number", "regex", "true", "false", "null", "undefined", "unary_expression", "update_expression"}
    | {"jsx_element", "jsx_fragment", "jsx_self_closing_element"}
)  # that names a class or a function of the project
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
    return function.child_by_field_name("return_type") is None and any(map(may_have_a_type, returned_by(function)))


def shows_what_it_loads(function: Node) -> bool:
    """Whether others see what a function gives to who shows a component that it loads (pipeline/languages/ts_loaded.py). A result type says
    nothing of that: ``import("./shop")`` shows all the same, and so does a part of what the function is given, ``all.Editor``, also as
    ``{ default: all.Editor }``."""
    body = function.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return True
    if function.child_by_field_name("return_type") is None:
        return shows_its_body(function)
    if (gives := returned_by(function)) and _IMPORTS.search(body.text or b"") is not None:
        return True
    taken = {name for given in parameters(function)[:1] for name in _identifiers(given.child_by_field_name("pattern") or given)}
    return any(value.type in _PARTS and not taken.isdisjoint(_identifiers(value)) for value in gives)


def may_have_a_type(value: Node | None) -> bool:
    if value is None or value.type in _WITHOUT_A_TYPE or value.text == b"undefined":
        return False
    if value.type in ("parenthesized_expression", "non_null_expression", "await_expression"):
        return any(may_have_a_type(c) for c in value.named_children if c.type != "comment")
    if value.type == "ternary_expression":
        return any(may_have_a_type(value.child_by_field_name(end)) for end in ("consequence", "alternative"))
    if value.type == "binary_expression":
        chooses = any(c.type in ("??", "||", "&&") for c in value.children)
        return chooses and any(may_have_a_type(value.child_by_field_name(side)) for side in ("left", "right"))
    return True


@dataclass(frozen=True)
class Statement:
    """One statement of a file, as others see it; of an import or a list of exports, one name in it."""

    names: frozenset[str]  # that it declares or writes to: by these the rest of the file knows it
    offers: frozenset[str]  # by these other files do
    says: bytes  # the part of its text by which it means something else
    text: bytes
    modules: frozenset[str] = frozenset()  # that it takes something from, as they are written
    takes: frozenset[str] = frozenset()  # the names that it takes there; `EVERYBODY`: all
    place: tuple[int, int] = (0, 0)  # from byte, to byte, in the file
    made_by: str = ""  # of ``const cart = z.object(…)`` the name ``z``, see `_made_by`

    @functools.cached_property
    def said(self) -> frozenset[str]:
        return words(self.says.decode("utf-8", "replace"))

    def __str__(self) -> str:
        own = (f"{_OWN}{name}" for name in sorted(self.names - self.offers))
        return " ".join((hashlib.blake2b(self.text, digest_size=6).hexdigest(), *sorted(self.offers), *own))


def digest(tree: Tree, source: bytes, *, component: bool = False) -> list[str]:
    """What :func:`changed` compares a later text of the file with. Empty for a file with a syntax error, which shows all of itself.
    ``component``: the file as a whole is its default export."""
    if tree.root_node.has_error:
        return []
    return [_kind(tree.root_node), *map(str, statements(tree, source, component=component))]


def changed(before: list[str], tree: Tree, source: bytes, *, component: bool = False, unknown: Set[str] = frozenset()) -> frozenset[str]:
    """The names by which others know what is something else than when the file's digest was *before*, what went and what came included.
    Also the file's own ones: an importer that names one finds it, exported or not."""
    if not before or tree.root_node.has_error or before[0] != _kind(tree.root_node):
        return frozenset({EVERYBODY})
    now = statements(tree, source, component=component)
    moved = {
        name.removeprefix(_OWN)
        for shown in came_or_went(before[1:], [str(statement) for statement in now])
        for name in shown.split(" ")[1:]
    }
    return frozenset(moved | passed_on(moved, now, unknown=unknown))


def passed_on(
    names: Set[str],
    shown: Sequence[Statement],
    modules: Set[str] = frozenset(),
    changed: Set[str] = frozenset(),
    unknown: Set[str] = frozenset(),
) -> frozenset[str]:
    """What a file offers that others see change with these *names* of its own, and with what is *changed* in the *modules* that it takes
    something from: the statements that say or take one of them, or say the name of such a statement, to the end. ``unknown``: the
    packages of which nobody here knows what a function gives. So what one is given makes no difference to what it made."""
    makers = {name for each in shown if each.modules and each.modules <= unknown for name in each.names}
    found, left, offers = set(names), list(shown), set[str]()

    def takes(each: Statement) -> bool:
        return not modules.isdisjoint(each.modules) and (EVERYBODY in each.takes or not changed.isdisjoint(each.takes))

    def follows(each: Statement) -> bool:
        by = each.names if each.made_by in makers else each.said  # its name can still be written to elsewhere in the file
        return takes(each) or not found.isdisjoint(by)

    while more := [each for each in left if follows(each)]:
        left = [each for each in left if not follows(each)]
        for each in more:
            found |= each.names
            offers |= each.offers
            if EVERYBODY in each.offers and takes(each):  # ``export * from``: each name as it is, but not the default
                offers |= changed - {DEFAULT}
    return frozenset(offers - {EVERYBODY})


def readers(
    edits: Mapping[str, Set[str]],
    importers: Mapping[str, Set[str]],
    taken: Callable[[str, str], Mapping[str, Set[str]]],
    said: Callable[[str], Set[str]],
    shown: Callable[[str], Sequence[Statement]],
    unknown: Callable[[str], Set[str]],
) -> set[str]:
    """The files that can see one of the *edits* (file -> what :func:`changed` said). A name goes from file to file along the imports that
    take it: who imports it sees it, and what the importer offers others by a statement that says it goes on from there. ``importers``: a
    file -> those that import it. ``taken``: what the first file takes from the second, by the module as it is written, `EVERYBODY` for all.
    ``said``: the words of a file. ``unknown``: see :func:`passed_on`. Each is asked once of a file, however many ways lead to it."""
    taken, said, shown, unknown = functools.cache(taken), functools.cache(said), functools.cache(shown), functools.cache(unknown)
    offers = {path: set(names) for path, names in edits.items()}
    todo, found = dict.fromkeys(offers), set[str]()
    while todo:
        path, _ = todo.popitem()
        changed = frozenset(offers[path])
        for other in sorted(importers.get(path, set())):
            by = {module: names for module, names in taken(other, path).items() if EVERYBODY in names or not changed.isdisjoint(names)}
            if not by:
                continue
            if any(not changed.isdisjoint(names) for names in by.values()) or DEFAULT in changed or not changed.isdisjoint(said(other)):
                found.add(other)
            more = passed_on(frozenset(), shown(other), by.keys(), changed, unknown(other)) - offers.get(other, set())
            if more:
                offers.setdefault(other, set()).update(more)
                todo[other] = None
    return found - edits.keys()


def words(text: str) -> frozenset[str]:
    return frozenset(_WORD.findall(text))


def masked(tree: Tree, source: bytes) -> bytes:
    """The text of a file with nothing in the bodies that it does not show, nor in the comments between its statements. Every other
    character keeps its place."""
    text = bytearray(source)
    between = [(node.start_byte, node.end_byte) for node in tree.root_node.named_children if node.type == "comment"]
    for start, end in [*((start, end) for start, end, _ in _hidden(tree.root_node, _found_in(tree))), *between]:
        text[start:end] = re.sub(rb"[^\n]", b" ", source[start:end])
    return bytes(text)


def _kind(root: Node) -> str:
    """A first import or export makes a script a module, whose other names are its own."""
    return "".join(sorted({c.type[0] for c in root.named_children if c.type in ("import_statement", "export_statement")})) or "-"


def statements(tree: Tree, source: bytes, *, component: bool = False) -> list[Statement]:
    """The statements of a file, without the comments between them. What stands on one line with what is kept, for by its line and
    column a function in it is known."""
    in_it, called = _found_in(tree), _called_constants(tree)
    writes, own, hidden = in_it.writes, in_it.own, _hidden(tree.root_node, in_it)
    script = _kind(tree.root_node) == "-"
    found, at, seen, end, declared = list[Statement](), 0, 0, 0, frozenset(own)
    for node in tree.root_node.named_children:
        if node.type == "comment":
            continue
        start, behind, end = node.start_byte, end, node.end_byte
        pieces = [b"" if behind and b"\n" not in source[behind:start] else b"\n"]
        while at < len(hidden) and hidden[at][0] < end:
            pieces += [source[start : hidden[at][0]], hidden[at][2]]
            start = hidden[at][1]
            at += 1
        text = b"".join((*pieces, source[start:end]))
        if node.type == "import_statement" or any(c.type == "export_clause" for c in node.named_children):
            found += (each := [*_one_by_one(node, pieces[0], source)])
            own |= {name for statement in each for name in statement.names}
            continue
        names, offers = _known_by(node)
        while seen < len(writes) and writes[seen].at < end:
            if writes[seen].outside and writes[seen].at >= node.start_byte:
                names |= writes[seen].names & declared
            seen += 1
        if component:
            offers |= {DEFAULT}
        offers |= names if script else frozenset()
        modules, place = _modules(node, source), (node.start_byte, end)
        takes, made_by = (_ALL, "") if modules else (frozenset[str](), _made_by(node))
        is_symbol = b" ".join((b"", *sorted(called.get(node.start_byte, ()))))
        found.append(Statement(names - _COMMONJS, offers - _COMMONJS, text, text + is_symbol, modules, takes, place, made_by))
    # the words of ``describe("a cart", ...)`` that the file does not know as names are nothing to anybody
    return found if script else [replace(each, names=each.names & (own | each.offers)) for each in found]


def _called_constants(tree: Tree) -> dict[int, set[bytes]]:
    """The byte where a ``const`` begins, and those of its names that the file calls, functions left out: ``const menu = cva(...)`` is a symbol
    for that alone, and then a call from another file leads to it. The call can stand in a body that others do not see."""
    made: dict[int, set[bytes]] = {}
    for node in tree.root_node.named_children:
        for part in node.named_children if node.type == "lexical_declaration" else ():
            name, value = part.child_by_field_name("name"), part.child_by_field_name("value")
            if name is not None and name.text and value is not None and value.type not in FUNCTIONS and value.type not in _WITHOUT_A_TYPE:
                made.setdefault(node.start_byte, set()).add(name.text)
    called = {name.text for name in QueryCursor(_called_query(tree.language)).captures(tree.root_node).get("called", ())} if made else set()
    return {start: names & called for start, names in made.items()}


def _hidden(root: Node, in_it: _Found) -> list[tuple[int, int, bytes]]:
    """Where that stands in the bodies which nobody outside looks into, in the order of the file, none inside another, and what a digest
    has in its place: all of a body, or of one that shows something the statements that do not lead there (:func:`_kept`)."""
    writes, built = in_it.writes, in_it.built
    places, whole = [write.at for write in writes], [(value.start_byte, value.end_byte) for value in _made_at_once(root)]
    values = [start for start, _ in whole]  # none of them in another
    writers: dict[str, set[int]] = {}  # name -> who gives it another value or member (:class:`_Write`)
    for write in writes:
        if write.by is not None:
            for name in write.names:
                writers.setdefault(name, set()).add(write.by)
    hidden: list[tuple[int, int, bytes]] = []
    around_it = 0  # where the functions end that began before
    for function in in_it.functions:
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
        gives = [r.start_byte for r in returned_by(function)] if shows_what_it_loads(function) else []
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


class _Found(NamedTuple):
    """What a file has in it, the lists in its order."""

    functions: list[Node]
    writes: list[_Write]
    built: list[int]  # where a class says what it is built on: ``walks(Animal)`` can give the class back, so it counts as what a body gives
    own: set[str]  # the names that the file declares


def _found_in(tree: Tree) -> _Found:
    parts = QueryCursor(_query(tree.language)).captures(tree.root_node)
    functions = sorted(parts.get("function", ()), key=lambda node: (node.start_byte, -node.end_byte))
    own, handed = _own_names([*functions, *parts.get("declares", ())]), parts.get("handed", ())
    written = [*parts.get("written", ()), *filter(None, map(_written_by_a_call, handed))]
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
    return _Found(functions, writes, sorted(node.start_byte for node in parts.get("built", ())), own)


def _written_by_a_call(handed: Node) -> Node | None:
    """What the call to which this is the first argument writes to: that argument itself, ``Object.assign(x, y)``, or the list that it puts
    something into, ``shops`` of ``shops.push(new Shop())``."""
    called = (
        handed.parent.parent.child_by_field_name("function") if handed.parent is not None and handed.parent.parent is not None else None
    )
    name = called.child_by_field_name("property") if called is not None else None
    if called is None or name is None:
        return None
    holder = called.child_by_field_name("object")
    if _text(name) in ARRAY_ADDS:
        return holder
    if holder is not None and holder.type == "member_expression":  # ``globalThis.Object``
        holder = holder.child_by_field_name("property")
    return handed if holder is not None and f"{_text(holder)}.{_text(name)}" in WRITES_FIRST_ARGUMENT else None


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


def _own_names(declarations: Iterable[Node]) -> set[str]:
    """The names that a file declares outside of its functions and classes, in any block, and those of its exports in CommonJS."""
    found, end = {*_COMMONJS}, 0
    for node in sorted(declarations, key=lambda node: (node.start_byte, -node.end_byte)):
        if node.start_byte < end:  # in a function or a class
            continue
        if node.type == "variable_declarator":
            name = node.child_by_field_name("name")
            found.update(_identifiers(name) if name is not None else ())
        elif (
            node.type in _NAMED and node.child_by_field_name("name") is not None
        ):  # not the callback of ``describe("a cart", () => {...})``
            found.update(_names(node))
        if node.type in FUNCTIONS or node.type in CLASSES:
            end = node.end_byte
    return found


def _names(node: Node) -> frozenset[str]:
    """The names that a declaration declares; of any other statement all that it says, for it may do something to each."""
    if node.type in _VARIABLES:
        parts = [part.child_by_field_name("name") for part in node.named_children if part.type == "variable_declarator"]
        return frozenset(name for part in parts if part is not None for name in _identifiers(part))
    if node.type == "ambient_declaration":
        return frozenset(name for part in node.named_children for name in _names(part))
    name = node.child_by_field_name("name") if node.type in _NAMED else None
    return frozenset({_text(name)}) if name is not None else words(_text(node))


def _known_by(node: Node) -> tuple[frozenset[str], frozenset[str]]:
    """The names by which its own file knows a statement, and those by which others do."""
    nobody = frozenset[str]()
    if node.type == "ambient_declaration" and any(c.type in ("module", "statement_block") for c in node.named_children):
        return _names(node), frozenset({EVERYBODY})  # ``declare global``, ``declare module "./shop"``: no import brings it
    if node.type != "export_statement":
        names = _names(node)
        given = names & _COMMONJS  # ``exports.open = open``, ``module.exports = {...}``
        return names, frozenset({DEFAULT, *words(_text(node))}) if given else nobody
    inside = node.child_by_field_name("declaration")
    marks = {c.type for c in node.children}
    if "default" in marks or "=" in marks:  # ``export default``, ``export = ``
        return _names(inside) if inside is not None else nobody, frozenset({DEFAULT})
    if inside is not None:
        return _names(inside), _names(inside)
    space = next((c for c in node.named_children if c.type == "namespace_export"), None)
    if space is not None:  # ``export * as shop from``
        return nobody, frozenset(_identifiers(space))
    return nobody, frozenset({EVERYBODY})


def _made_by(node: Node) -> str:
    """Of ``export const cart = z.object(…)`` the first name of what is called, ``z``. "" where the text says what it is, ``const cart: Cart
    = make()``, ``make<Cart>()``; and where it is no symbol that stands for itself, so that who uses it is linked to what it is made with:
    ``const { a } = make(…)`` and ``memo(…)``; or where it can load a component with what it is given, for who shows it is linked to that one:
    ``lazy(load)``. One that is exported by a statement of its own is not looked at."""
    declared = node.child_by_field_name("declaration") if node.type == "export_statement" else None
    parts = declared.named_children if declared is not None and declared.type == "lexical_declaration" else []
    parts = [part for part in parts if part.type == "variable_declarator"]
    if len(parts) != 1 or parts[0].child_by_field_name("type") is not None:
        return ""
    name, called = parts[0].child_by_field_name("name"), parts[0].child_by_field_name("value")
    if name is None or name.type != "identifier" or called is None or called.type != "call_expression":
        return ""
    function = called.child_by_field_name("function")
    last = function.child_by_field_name("property") if function is not None and function.type == "member_expression" else function
    if (last is not None and _text(last) in WRAPPERS) or _is_given_a_loader(called):
        return ""
    while called is not None and called.type in ("call_expression", "member_expression"):
        if called.child_by_field_name("type_arguments") is not None:
            return ""
        called = called.child_by_field_name("function" if called.type == "call_expression" else "object")
    return _text(called) if called is not None and called.type == "identifier" else ""


def _is_given_a_loader(value: Node | None) -> bool:
    """Whether a call, or one that its result goes through, is given what pipeline/languages/ts_loaded.py looks into: a function that does
    ``import(…)``, as ``{ loader: … }`` too, one that hands a function on, ``() => retry(load)``, or the name of one."""
    while value is not None and value.type in ("call_expression", "member_expression", "await_expression", "parenthesized_expression"):
        arguments = value.child_by_field_name("arguments")
        left = list(arguments.named_children) if arguments is not None else []
        while left:
            given = left.pop()
            if given.type in ("identifier", "member_expression", "shorthand_property_identifier"):
                return True
            if given.type in FUNCTIONS and (b"import(" in (given.text or b"") or any(map(_is_given_a_loader, returned_by(given)))):
                return True
            for part in given.named_children if given.type == "object" else ():
                if _text(part.child_by_field_name("key") or part.child_by_field_name("name") or part) == "loader":
                    left.append(part.child_by_field_name("value") or part)
        value = value.child_by_field_name("function") or value.child_by_field_name("object") or next(iter(value.named_children), None)
    return False


def _one_by_one(node: Node, begins: bytes, source: bytes) -> Iterator[Statement]:
    """One statement for each name of an import or a list of exports, so that another name beside it is an edit of that name alone."""
    exports = node.type == "export_statement"
    modules = _modules(node, source)
    kind = b" ".join(c.text or b"" for c in node.children if not c.is_named)
    parts = [node]
    while parts:
        part = parts.pop()
        if part.type in ("export_specifier", "import_specifier"):
            name, alias = (part.child_by_field_name(field) for field in ("name", "alias"))
            takes, known = _text(name or part), _text(alias or name or part)
        elif part.type in ("namespace_import", "import_require_clause"):
            takes, known = EVERYBODY, next(_identifiers(part), "")
        elif part.type == "identifier":  # ``import Home from``
            takes, known = DEFAULT, _text(part)
        else:
            parts += reversed(part.named_children)
            continue
        text = b" ".join((begins, kind, part.type.encode(), part.text or b"", *(module.encode() for module in modules)))
        own, others = (frozenset(), frozenset({known})) if exports else (frozenset({known}), frozenset())
        taken = frozenset({takes})
        yield Statement(own, others, b"" if modules else takes.encode(), text, modules, taken if modules else frozenset())


def _modules(node: Node, source: bytes) -> frozenset[str]:
    """The modules that a statement takes something from, as they are written: of an import and an ``export ... from`` the one named there,
    of any other those that it loads, ``const shop = require("./shop")``, ``const Shop = lazy(() => import("./shop"))``."""
    named = node.child_by_field_name("source")
    if named is None:  # ``import shop = require("./shop")``
        clause = next((c for c in node.named_children if c.type == "import_require_clause"), None)
        named = clause.child_by_field_name("source") if clause is not None else None
    if named is not None:
        return frozenset({_text(named).strip("'\"")})
    return frozenset(found.decode("utf-8", "replace") for found in _LOADS.findall(source[node.start_byte : node.end_byte]))


def _identifiers(node: Node) -> Iterator[str]:
    stack = [node]
    while stack:
        each = stack.pop()
        if each.type in ("identifier", "type_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"):
            yield _text(each)
        stack += each.named_children


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", "replace")


def called_names(language: Language) -> str:
    """What finds the names that a file calls, makes with ``new`` or uses as a tag, as ``called``."""
    has_tags = language.id_for_node_kind("jsx_opening_element", True) is not None  # the grammar for ``.ts`` has none
    tags = "(jsx_opening_element name: (identifier) @called) (jsx_self_closing_element name: (identifier) @called)"
    return f"(call_expression function: (identifier) @called) (new_expression constructor: (identifier) @called) {tags if has_tags else ''}"


@functools.cache
def _called_query(language: Language) -> Query:
    return Query(language, called_names(language))


@functools.cache
def _query(language: Language) -> Query:
    """Every function, what else declares a name, what is given another value or another member (``x = 1``, ``x.a ??= 1``, ``[x] = y``, ``x++``, ``delete x.a``,
    ``for (x of y)``), what a class is built on, and what is handed to a method as its first argument."""
    functions = " ".join(f"({kind}) @function" for kind in sorted(FUNCTIONS))
    names = " ".join(f'"{name.decode()}"' for name in sorted(_WRITERS))
    declares = " ".join(f"({kind}) @declares" for kind in sorted({"variable_declarator", *CLASSES, *_NAMED} - FUNCTIONS))
    return Query(
        language,
        f"""{functions} {declares}
        (assignment_expression left: (_) @written) (augmented_assignment_expression left: (_) @written)
        (update_expression argument: (_) @written) (unary_expression operator: "delete" argument: (_) @written)
        (for_in_statement !kind left: (_) @written) (class_heritage) @built
        (call_expression function: (member_expression property: (_) @_name) arguments: (arguments . (_) @handed) (#any-of? @_name {names}))""",
    )
